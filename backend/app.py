# Import compatibility patch for Python 3.14+
try:
    import flask_compat_patch
except Exception as e:
    print(f"Warning: Could not import flask_compat_patch: {e}")
    pass

from flask import Flask, render_template, jsonify, request, redirect, url_for, session, flash
from werkzeug.security import generate_password_hash, check_password_hash
from dotenv import load_dotenv
import os
import hashlib
import json
import time
import re
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path
from authlib.integrations.flask_client import OAuth
from db_config import get_db_connection, create_database, create_tables
import matcher
from adapters import fees, media, official, places, universe
from adapters import scholarships as scholarships_adapter
from university_store import uni_store
import live_data

load_dotenv()

app = Flask(__name__)

FLASK_SECRET_KEY = os.environ.get('FLASK_SECRET_KEY')
if not FLASK_SECRET_KEY:
    raise RuntimeError(
        'FLASK_SECRET_KEY is not set. Generate one with '
        '`python -c "import secrets; print(secrets.token_hex(32))"` and set it as an '
        'environment variable — a random key generated at import time would silently '
        'invalidate every session on every restart.'
    )
app.secret_key = FLASK_SECRET_KEY

# Session configuration to prevent data leakage
app.config['SESSION_TYPE'] = 'filesystem'
app.config['SESSION_PERMANENT'] = False
app.config['SESSION_USE_SIGNER'] = True
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=24)

# Google OAuth configuration — loaded from environment, never hardcoded.
app.config['GOOGLE_CLIENT_ID'] = os.environ.get('GOOGLE_CLIENT_ID', '')
app.config['GOOGLE_CLIENT_SECRET'] = os.environ.get('GOOGLE_CLIENT_SECRET', '')
if not app.config['GOOGLE_CLIENT_ID'] or not app.config['GOOGLE_CLIENT_SECRET']:
    print("Warning: GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET not set — Google sign-in will not work.")

oauth = OAuth(app)
google = oauth.register(
    name='google',
    client_id=app.config['GOOGLE_CLIENT_ID'],
    client_secret=app.config['GOOGLE_CLIENT_SECRET'],
    server_metadata_url='https://accounts.google.com/.well-known/openid-configuration',
    client_kwargs={'scope': 'openid email profile'}
)

live_data.warm()  # fill the data cache in the background; nothing waits on it

# Initialize database on startup
with app.app_context():
    try:
        print("Attempting to connect to database...")
        create_database()
        create_tables()
        # Check if universities exist, if not try loading them
        conn = get_db_connection()
        if conn:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM universities")
            count = cursor.fetchone()[0]
            cursor.close()
            conn.close()
            print(f"Database initialized with {count} universities")
        else:
            print("Warning: Could not connect to database. Using the university store.")
    except Exception as e:
        print(f"Warning: Error initializing database: {e}")
        print("App will use the university store for data operations.")

def hash_password(password):
    """Salted, slow hash (Werkzeug's scrypt-backed PBKDF2) — SHA-256 alone is
    fast-by-design and crackable at billions of guesses/sec on a GPU, which is
    exactly wrong for password storage."""
    return generate_password_hash(password)

def verify_password(password, hash):
    """Verify password against hash. Existing accounts with an old raw
    SHA-256 hash (64 hex chars, no algorithm prefix) won't match — this is
    intentional, not a bug: those hashes were never safe to keep honoring."""
    return check_password_hash(hash, password)

# Add response headers to prevent caching of user-specific pages
@app.after_request
def add_no_cache_headers(response):
    """Add headers to prevent caching of sensitive pages"""
    if request.endpoint and request.endpoint in ['dashboard', 'profile', 'perfect_matches', 'favorites']:
        response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate, private'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
    return response

def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login', next=request.url))
        return f(*args, **kwargs)
    return decorated_function

def get_user_by_id(user_id):
    """Fetch user from database"""
    conn = get_db_connection()
    if not conn:
        return None
    
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM users WHERE id = ?", (user_id,))
    row = cursor.fetchone()
    cursor.close()
    conn.close()
    if row:
        return dict(row)
    return None

def get_onboarding_answers(user_id):
    """Get user's onboarding answers"""
    conn = get_db_connection()
    if not conn:
        return None
    
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM onboarding_responses WHERE user_id = ?", (user_id,))
    row = cursor.fetchone()
    cursor.close()
    conn.close()
    if row:
        result = dict(row)
        # Ensure completed is properly converted to int for consistent checking
        if 'completed' in result:
            # Convert to int: 1 for completed, 0 for not completed
            result['completed'] = 1 if result['completed'] else 0
        else:
            result['completed'] = 0
        return result
    return None

def parse_cost_str(cost_str):
    """Parse a cost string like 'AUD $40000-60000' into a float (average of range)."""
    if not cost_str:
        return None
    try:
        s = str(cost_str).strip()
        
        # Check for N/A or similar
        if s.upper() in ['N/A', 'NA', 'TBD', 'TBA', 'VARIES', '-', '']:
            return None
        
        # If there are semicolons, take the first value (e.g., "$1800 (UG); $1200 (PG)")
        if ';' in s:
            s = s.split(';')[0].strip()
        
        # Remove common tokens and symbols
        s = s.replace('~', '').replace('≈', '')  # Handle approximate symbols
        
        # Remove text in parentheses like "(International UG)"
        import re
        s = re.sub(r'\([^)]*\)', '', s)
        
        # Remove currency symbols and separators (but keep spaces for now to handle "35000 - 55000")
        for token in ['$', 'AUD', 'USD', 'EUR', 'ETB', 'Birr', ',']:
            s = s.replace(token, '')
        
        s = s.strip()
        
        # Handle ranges like "8500-12000" or "35000 - 55000" (with or without spaces)
        if '-' in s:
            # Split and strip spaces from each part
            parts = [p.strip() for p in s.split('-')]
            if len(parts) == 2 and parts[0] and parts[1]:
                try:
                    val1 = float(parts[0])
                    val2 = float(parts[1])
                    return (val1 + val2) / 2.0
                except:
                    pass
        
        # Remove any remaining spaces
        s = s.replace(' ', '')
        
        # Try to parse as a number
        return float(s) if s else None
    except Exception:
        return None

# ============ Authentication Routes ============

def site_counts():
    """Headline numbers for public pages, from the live OpenAlex totals ."""
    t = live_data.totals()
    if t['universities']:
        return t
    try:
        return {'universities': len(uni_store.get_all_universities()), 'countries': len(uni_store.get_countries())}
    except Exception as exc:
        print(f"site_counts failed: {exc}")
        return {'universities': 0, 'countries': 0}


@app.route('/api/site-counts')
def api_site_counts():
    """Public numbers for the marketing site; open to any origin because it carries no user data."""
    resp = jsonify(site_counts())
    resp.headers['Access-Control-Allow-Origin'] = '*'
    resp.headers['Cache-Control'] = 'public, max-age=3600'
    return resp


@app.route('/api/countries')
def api_countries():
    """Every country that has universities, with how many."""
    return jsonify({'countries': live_data.countries()})


@app.route('/api/universities')
def api_universities():
    """Search universities worldwide: ?country=CA&q=toronto&page=1&per_page=25&sort=research|name"""
    try:
        data = live_data.universities(
            country=request.args.get('country') or None,
            q=(request.args.get('q') or '').strip() or None,
            page=request.args.get('page', 1),
            per_page=request.args.get('per_page', 25),
            sort=request.args.get('sort', 'research'),
        )
        return jsonify(data)
    except (ValueError, TypeError):
        return jsonify({'error': 'Invalid paging values'}), 400


@app.route('/api/cost-index')
def api_cost_index():
    """Price level of a country, US = 100 (World Bank). ?country=CA"""
    code = (request.args.get('country') or '').upper()
    level = live_data.price_level(code)
    return (jsonify({'country': code, 'price_level': level}), 200) if level is not None else (jsonify({'error': 'No data for that country'}), 404)


@app.route('/api/convert')
def api_convert():
    """Currency conversion: ?amount=1000&from=USD&to=INR"""
    try:
        out = live_data.convert(request.args.get('amount', 1), request.args.get('from', 'USD'), request.args.get('to', 'USD'))
    except (ValueError, TypeError):
        return jsonify({'error': 'Invalid amount'}), 400
    return (jsonify({'result': out}), 200) if out is not None else (jsonify({'error': 'Unknown currency'}), 404)


@app.route('/api/universities/<uni_id>')
def api_university(uni_id):
    uni = live_data.university(uni_id)
    return (jsonify(uni), 200) if uni else (jsonify({'error': 'University not found'}), 404)


@app.context_processor
def inject_site_counts():
    counts = dict(site_counts())
    try:
        counts['searchable'] = len({(u.get('university_name') or '').strip().lower() for u in uni_store.get_all_universities() if u.get('university_name')})
    except Exception:
        counts['searchable'] = 0
    return {'site_counts': counts}


@app.route('/')
def landing():
    """The public home page. People who are already signed in go straight on to their dashboard or onboarding."""
    if 'user_id' in session:
        answers = get_onboarding_answers(session['user_id'])
        if answers and answers.get('completed'):
            return redirect(url_for('dashboard'))
        return redirect(url_for('check_onboarding'))
    rows = uni_store.get_all_universities()
    seen, featured = set(), []
    for u in rows:
        name = (u.get('university_name') or '').strip()
        if name and name.lower() not in seen and u.get('image_url'):
            seen.add(name.lower())
            featured.append({'name': name, 'city': u.get('city') or '', 'country': u.get('country') or '', 'image_url': u.get('image_url')})
    by_country = {}
    for u in featured:
        by_country.setdefault(u['country'], []).append(u)
    # a few from each country, so the page shows the whole range of the data
    mixed = [u for group in zip(*[g for g in by_country.values()]) for u in group] if len(by_country) > 1 else featured
    stats = {'courses': len(rows), 'countries': len({(u.get('country') or '').strip() for u in rows if u.get('country')})}
    return render_template('landing.html', featured=(mixed or featured)[:6], stats=stats)


@app.route('/landing')
def landing_legacy():
    return redirect(url_for('landing'), code=301)


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'GET' and 'user_id' in session:
        return redirect(url_for('dashboard'))
    if request.method == 'POST':
        email = request.form.get('email', '').strip()
        password = request.form.get('password', '')
        
        if not email or not password:
            flash('Email and password are required', 'error')
            return render_template('login.html')
        
        conn = get_db_connection()
        if not conn:
            flash('Database connection error', 'error')
            return render_template('login.html')
        
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM users WHERE email = ?", (email,))
        row = cursor.fetchone()
        cursor.close()
        conn.close()
        
        if row:
            user = dict(row)
            if verify_password(password, user['password_hash']):
                # Clear any existing session data first
                session.clear()
                # Set new session data
                session['user_id'] = user['id']
                session['email'] = user['email']
                session['username'] = user['username']
                flash('Login successful!', 'success')
                # Check if onboarding is already completed
                answers = get_onboarding_answers(user['id'])
                if answers and answers.get('completed') == 1:
                    # Back to the page they were trying to open, if it is on this site
                    dest = request.args.get('next') or request.form.get('next') or ''
                    from urllib.parse import urlparse
                    parts = urlparse(dest)
                    if dest and not parts.netloc and dest.startswith('/') and not dest.startswith('//'):
                        return redirect(dest)
                    if parts.netloc == request.host:
                        return redirect(parts.path + (('?' + parts.query) if parts.query else ''))
                    return redirect(url_for('dashboard'))
                # User hasn't completed onboarding yet
                return redirect(url_for('check_onboarding'))
        
        flash('Invalid email or password', 'error')
    
    return render_template('login.html')

@app.route('/signup', methods=['GET', 'POST'])
def signup():
    if request.method == 'GET' and 'user_id' in session:
        return redirect(url_for('dashboard'))
    if request.method == 'POST':
        email = request.form.get('email', '').strip()
        password = request.form.get('password', '')
        confirm_password = request.form.get('confirm_password', '')
        username = request.form.get('username', '').strip()
        first_name = request.form.get('first_name', '').strip()
        last_name = request.form.get('last_name', '').strip()
        
        # Validation
        if not all([email, password, confirm_password, username]):
            flash('All fields are required', 'error')
            return render_template('signup.html')
        
        if password != confirm_password:
            flash('Passwords do not match', 'error')
            return render_template('signup.html')
        
        if len(password) < 6:
            flash('Password must be at least 6 characters', 'error')
            return render_template('signup.html')
        
        conn = get_db_connection()
        if not conn:
            flash('Database connection error', 'error')
            return render_template('signup.html')
        
        cursor = conn.cursor()
        
        # Check if user exists
        cursor.execute("SELECT id FROM users WHERE email = ?", (email,))
        if cursor.fetchone():
            flash('Email already registered', 'error')
            cursor.close()
            conn.close()
            return render_template('signup.html')
        
        try:
            cursor.execute('''
                INSERT INTO users (email, username, password_hash, first_name, last_name)
                VALUES (?, ?, ?, ?, ?)
            ''', (email, username, hash_password(password), first_name, last_name))
            conn.commit()
            
            # Get the new user's ID
            cursor.execute("SELECT id FROM users WHERE email = ?", (email,))
            row = cursor.fetchone()
            user_id = row[0] if row else None
            
            session['user_id'] = user_id
            session['email'] = email
            session['username'] = username
            
            cursor.close()
            conn.close()
            
            # Clear any existing session and set new user session
            session.clear()
            session['user_id'] = user_id
            session['email'] = email
            session['username'] = username
            
            flash('Account created successfully!', 'success')
            return redirect(url_for('onboarding'))
        except Exception as e:
            flash(f'Error creating account: {str(e)}', 'error')
        
        cursor.close()
        conn.close()
    
    return render_template('signup.html')

@app.route('/auth/google')
def google_login():
    redirect_uri = url_for('google_callback', _external=True)
    return google.authorize_redirect(redirect_uri)

@app.route('/auth/google/callback')
def google_callback():
    try:
        token = google.authorize_access_token()
        user_info = token.get('userinfo')
        
        if not user_info:
            flash('Failed to get user information', 'error')
            return redirect(url_for('login'))
        
        email = user_info.get('email')
        username = user_info.get('name', email.split('@')[0])
        
        conn = get_db_connection()
        if not conn:
            flash('Database connection error', 'error')
            return redirect(url_for('login'))
        
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM users WHERE email = ?", (email,))
        row = cursor.fetchone()
        
        if not row:
            # Create new user
            cursor.execute('''
                INSERT INTO users (email, username, is_oauth_user, oauth_provider)
                VALUES (?, ?, 1, 'google')
            ''', (email, username))
            conn.commit()
            cursor.execute("SELECT id FROM users WHERE email = ?", (email,))
            row = cursor.fetchone()
        
        user_id = row[0] if row else None
        # Clear any existing session data first
        session.clear()
        # Set new session data
        session['user_id'] = user_id
        session['email'] = email
        session['username'] = username
        
        cursor.close()
        conn.close()
        
        # Check if onboarding is already completed for Google users
        answers = get_onboarding_answers(user_id)
        if answers:
            completed = answers.get('completed')
            if completed == 1 or completed is True or str(completed) == '1':
                return redirect(url_for('dashboard'))
        return redirect(url_for('check_onboarding'))
    
    except Exception as e:
        flash(f'Google login failed: {str(e)}', 'error')
        return redirect(url_for('login'))

@app.route('/logout')
def logout():
    session.clear()
    flash('Logged out successfully', 'success')
    return redirect(url_for('landing'))

# ============ Onboarding Routes ============

@app.route('/check-onboarding')
@login_required
def check_onboarding():
    """Check if user has completed onboarding"""
    user_id = session['user_id']
    answers = get_onboarding_answers(user_id)
    
    if answers and answers.get('completed') == 1:
        # Onboarding completed, go to dashboard
        return redirect(url_for('dashboard'))
    
    # Onboarding not completed, go to onboarding page
    return redirect(url_for('onboarding'))

@app.route('/onboarding')
@login_required
def onboarding():
    """Onboarding page - redirect to dashboard if already completed"""
    user_id = session['user_id']
    
    # Check if onboarding is already completed
    answers = get_onboarding_answers(user_id)
    if answers and answers.get('completed') == 1:
        # Already completed, redirect to dashboard
        return redirect(url_for('dashboard'))
    
    # Show onboarding form
    user = get_user_by_id(user_id)
    return render_template('onboarding.html', username=user['username'] if user else 'Student')


@app.route('/api/filters', methods=['GET'])
@login_required
def get_filter_data():
    """Return filter options (countries, budget range) using DB if available, else the university store."""
    try:
        # Filters come from the university store
        countries = [c['name'] for c in live_data.countries()] or uni_store.get_countries() or []
        universities = uni_store.get_all_universities()
        costs = []
        for u in universities:
            try:
                c = parse_cost_str(u.get('total_estimated_cost'))
                if c is None:
                    # try tuition + living
                    t = parse_cost_str(u.get('tuition_fee_annual'))
                    l = parse_cost_str(u.get('living_cost_annual'))
                    if t is not None or l is not None:
                        c = (t or 0) + (l or 0)
                if c is not None:
                    costs.append(c)
            except Exception:
                continue

        budget_min = min(costs) if costs else 0
        budget_max = max(costs) if costs else 100000

        # Average cost per country
        country_costs = {}
        for u in universities:
            country = (u.get('country') or '').strip()
            if not country:
                continue
            val = parse_cost_str(u.get('total_estimated_cost'))
            if val is None:
                t = parse_cost_str(u.get('tuition_fee_annual'))
                l = parse_cost_str(u.get('living_cost_annual'))
                if t is not None or l is not None:
                    val = (t or 0) + (l or 0)
            if val is None:
                continue
            country_costs.setdefault(country, []).append(val)

        avg_cost_by_country = {c: (sum(vals) / len(vals)) for c, vals in country_costs.items()} if country_costs else {}

        return jsonify({'countries': countries, 'budget_min': budget_min, 'budget_max': budget_max, 'avg_cost_by_country': avg_cost_by_country})
    except Exception as e:
        return jsonify({'countries': [], 'budget_min': 0, 'budget_max': 100000})


@app.route('/api/scholarships/universities')
@login_required
def api_scholarship_universities():
    """Universities in any country, live from OpenAlex: ?country=CA&q=toronto&page=1"""
    code = (request.args.get('country') or '').upper() or None
    q = (request.args.get('q') or '').strip() or None
    data = live_data.universities(country=code, q=q, page=request.args.get('page', 1), per_page=20, sort='research')
    return jsonify({'total': data.get('total', 0), 'page': data.get('page', 1), 'universities': [
        {'id': u['id'], 'name': u['name'], 'city': u.get('city') or '', 'country': u.get('country') or '', 'website': u.get('website') or '', 'papers': u.get('papers') or 0, 'lat': u.get('lat'), 'lon': u.get('lon')} for u in data.get('results', [])]})


@app.route('/api/scholarships/national')
@login_required
def api_scholarship_national():
    """Official national programmes for a country, each page's own description read live. ?country=GB"""
    code = (request.args.get('country') or '').upper()
    if not re.fullmatch(r'[A-Z]{2}', code):
        return jsonify({'error': 'Choose a country'}), 400
    data = _cached(f'national|{code}', lambda: official.programmes(code), 24 * 3600)
    return jsonify({'programmes': data or [], 'country': next((c['name'] for c in live_data.countries() if c['code'] == code), code)})


@app.route('/api/scholarships/lookup')
@login_required
def api_scholarship_lookup():
    """What one university's own scholarship pages list. ?uni_id=I185261750 (any university) or a table id. Stored for a week."""
    uid = (request.args.get('uni_id') or request.args.get('university_id') or '').strip()
    uni = _find_university(uid)
    if not uni:
        return jsonify({'error': 'Unknown university'}), 404
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("CREATE TABLE IF NOT EXISTS scholarship_lookups (university_ref VARCHAR(32) PRIMARY KEY, payload TEXT, fetched_at VARCHAR(32))")
        cur.execute("SELECT payload, fetched_at FROM scholarship_lookups WHERE university_ref = ?", (uid,))
        row = cur.fetchone()
        if row and (datetime.utcnow() - datetime.strptime(row[1], '%Y-%m-%d %H:%M:%S')).days < 7:
            return jsonify(json.loads(row[0]))
        result = scholarships_adapter.lookup(uni.get('website'))
        result['website'] = uni.get('website') or ''
        result['checked_at'] = datetime.utcnow().strftime('%Y-%m-%d')
        rec = uni.get('record') or {}
        if not rec:  # a university we also hold records for: show what those records name
            cur.execute("SELECT scholarships FROM universities WHERE LOWER(university_name) = ? AND scholarships IS NOT NULL AND scholarships <> '' LIMIT 1", ((uni.get('name') or '').lower(),))
            r2 = cur.fetchone()
            rec = {'scholarships': r2[0]} if r2 else {}
        result['on_file'] = [p.strip(' .') for p in re.split(r'\s*;\s*|[\r\n]+', rec.get('scholarships') or '') if len(p.strip()) > 3]
        cur.execute("INSERT OR REPLACE INTO scholarship_lookups (university_ref, payload, fetched_at) VALUES (?, ?, ?)", (uid, json.dumps(result), datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')))
        conn.commit()
        return jsonify(result)
    finally:
        conn.close()


@app.route('/api/onboarding/questions', methods=['GET'])
@login_required
def get_onboarding_questions():
    """Get all onboarding questions"""
    questions = [
        {
            'id': 1,
            'question': 'Which countries are you interested in studying?',
            'type': 'multi-select',
            'options': ['Canada', 'USA', 'UK', 'Australia', 'Germany', 'France', 'Netherlands', 'Sweden', 'Ethiopia', 'Argentina', 'Other']
        },
        {
            'id': 2,
            'question': 'What level of study are you interested in?',
            'type': 'single-select',
            'options': ['Undergraduate', 'Postgraduate', 'Masters', 'PhD', 'Diploma']
        },
        {
            'id': 3,
            'question': 'What is your preferred field of study?',
            'type': 'text',
            'placeholder': 'e.g., Computer Science, Engineering, Business'
        },
        {
            'id': 4,
            'question': 'How many years do you plan to study?',
            'type': 'number',
            'placeholder': '2-5'
        },
        {
            'id': 5,
            'question': 'What is your annual budget for tuition and living (in USD)?',
            'type': 'range',
            'min': 5000,
            'max': 100000,
            'step': 1000,
            'currency': 'USD'
        },
        {
            'id': 6,
            'question': 'What factors are most important to you? (Select all that apply)',
            'type': 'multi-select',
            'options': ['Good Rankings', 'Affordable', 'Scholarship Opportunities', 'Work Opportunities', 'Campus Life', 'Location', 'Specific Specialization']
        },
        {
            'id': 7,
            'question': 'How confident are you about your academic readiness?',
            'type': 'single-select',
            'options': ['Very Confident', 'Confident', 'Somewhat Confident', 'Need Preparation']
        },
        {
            'id': 8,
            'question': 'English language proficiency:',
            'type': 'single-select',
            'options': ['Native Speaker', 'Fluent', 'Intermediate', 'Beginner', 'Need to Prepare']
        },
        {
            'id': 9,
            'question': 'What aspect of campus life is most important?',
            'type': 'single-select',
            'options': ['Academic Excellence', 'Diverse Community', 'Social Activities', 'Research Opportunities', 'Sports and Recreation']
        },
        {
            'id': 10,
            'question': 'Do you have any special interests or requirements?',
            'type': 'text',
            'placeholder': 'e.g., Sports, Music, Religious Community'
        },
        {
            'id': 11,
            'question': 'Are you looking for scholarship opportunities?',
            'type': 'single-select',
            'options': ['Essential', 'Important', 'Nice to Have', 'Not Required']
        },
        {
            'id': 12,
            'question': 'When do you plan to start your studies?',
            'type': 'single-select',
            'options': ['Next Month', 'Next 3 Months', 'Next 6 Months', 'Next Year']
        }
    ]
    return jsonify(questions)

@app.route('/api/onboarding/save', methods=['POST'])
@login_required
def save_onboarding_responses():
    """Save user's onboarding responses"""
    data = request.get_json()
    user_id = session['user_id']
    
    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database connection error'}), 500
    
    ensure_onboarding_columns()
    cursor = conn.cursor()
    
    try:
        # Check if user already has onboarding data
        cursor.execute("SELECT id FROM onboarding_responses WHERE user_id = ?", (user_id,))
        existing = cursor.fetchone()
        
        values = {
            'user_id': user_id,
            'question_1_preferred_countries': data.get('q1'),
            'question_2_study_level': data.get('q2'),
            'question_3_preferred_stream': data.get('q3'),
            'question_4_duration_years': int(data.get('q4', 0)) if data.get('q4') else None,
            'question_5_budget_min': float(data.get('q5_min', 0)) if data.get('q5_min') else None,
            'question_5_budget_max': float(data.get('q5_max', 0)) if data.get('q5_max') else None,
            'question_6_important_factors': data.get('q6'),
            'question_7_admission_readiness': data.get('marks') or data.get('q7'),
            'question_8_language_proficiency': data.get('q8'),
            'question_9_campus_life': data.get('q9'),
            'question_10_special_interests': data.get('q10'),
            'question_11_scholarship_need': 1 if (data.get('scholarship') == 'Yes' or data.get('q11') == 'Essential') else 0,
            'question_11_scholarship_interest': data.get('scholarship') or '',
            'nationality': data.get('nationality') or '',
            'question_12_start_date': data.get('q12'),
            'matcher_version': 0,
            'completed': 1
        }
        
        if existing:
            update_parts = []
            update_values = []
            for key, value in values.items():
                if key != 'user_id':
                    col_name = key
                    update_parts.append(f"{col_name} = ?")
                    update_values.append(value)
            update_values.append(user_id)
            
            update_query = f"UPDATE onboarding_responses SET {', '.join(update_parts)} WHERE user_id = ?"
            cursor.execute(update_query, update_values)
        else:
            cols = list(values.keys())
            placeholders = ', '.join(['?'] * len(values))
            insert_query = f"INSERT INTO onboarding_responses ({', '.join(cols)}) VALUES ({placeholders})"
            cursor.execute(insert_query, list(values.values()))
        
        conn.commit()
        
        # Calculate and save matches - with the university store
        recompute_matches(user_id)
        
        return jsonify({'success': True, 'message': 'Onboarding responses saved successfully'})
    
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    
    finally:
        cursor.close()
        conn.close()

_onboarding_columns_ready = False


def ensure_onboarding_columns():
    """Columns added after the first release. Safe to call on every request; it only alters the table once."""
    global _onboarding_columns_ready
    if _onboarding_columns_ready:
        return
    conn = get_db_connection()
    if not conn:
        return
    try:
        cur = conn.cursor()
        for column, ddl in (('nationality', 'VARCHAR(100)'), ('question_11_scholarship_interest', 'VARCHAR(20)'), ('matcher_version', 'INT DEFAULT 0')):
            try:
                cur.execute(f"SELECT {column} FROM onboarding_responses LIMIT 1")
                cur.fetchall()
            except Exception:
                cur.execute(f"ALTER TABLE onboarding_responses ADD COLUMN {column} {ddl}")
                conn.commit()
        cur.close()
        _onboarding_columns_ready = True
    finally:
        conn.close()


def recompute_matches(user_id):
    """Score every university against this person's answers and store the ones worth showing."""
    answers = get_onboarding_answers(user_id)
    if not answers or not answers.get('completed'):
        return 0
    conn = get_db_connection()
    if not conn:
        raise RuntimeError('Database connection error')
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM universities")
        rows = []
        for uni in (dict(r) for r in cur.fetchall()):
            score, reasons = matcher.score_university(answers, uni)
            if score >= 35 and uni.get('id') is not None:
                rows.append((user_id, uni['id'], score, '; '.join(reasons) or 'Fits your profile on cost, level and course'))
        cur.execute("DELETE FROM university_matches WHERE user_id = ?", (user_id,))
        for i in range(0, len(rows), 150):
            batch = rows[i:i + 150]
            cur.execute("INSERT OR REPLACE INTO university_matches (user_id, university_id, match_score, match_reason) VALUES "
                        + ", ".join(["(?, ?, ?, ?)"] * len(batch)), [v for row in batch for v in row])
        cur.execute("UPDATE onboarding_responses SET matcher_version = ? WHERE user_id = ?", (matcher.MATCHER_VERSION, user_id))
        conn.commit()
        cur.close()
        return len(rows)
    finally:
        conn.close()


def ensure_matches(user_id):
    """Matches are worked out from the saved answers. If the scoring rules have changed since, redo them once."""
    try:
        ensure_onboarding_columns()
        answers = get_onboarding_answers(user_id)
        if answers and answers.get('completed') and int(answers.get('matcher_version') or 0) != matcher.MATCHER_VERSION:
            recompute_matches(user_id)
    except Exception as exc:
        print(f"ensure_matches failed for {user_id}: {exc}")


# ============ Perfect Matches & Dashboard Routes ============

_ALIASES = {'usa': 'US', 'united states': 'US', 'us': 'US', 'america': 'US', 'uk': 'GB', 'united kingdom': 'GB', 'england': 'GB', 'uae': 'AE'}


def _chosen_codes(answers):
    """ISO codes of the countries the student picked."""
    codes = []
    for wanted in matcher._list((answers or {}).get('question_1_preferred_countries')):
        code = _ALIASES.get(wanted.lower()) or next((c['code'] for c in live_data.countries() if c['name'].lower() == wanted.lower()), None)
        if code and code not in codes:
            codes.append(code)
    return codes


def _norm_name(name):
    return re.sub(r'[^a-z0-9]+', ' ', (name or '').lower()).strip()


def _stored_matches(user_id):
    """Matches we scored from our own university records (these have fees, scholarships and entry requirements), one per university."""
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT u.university_id, u.university_name, u.country, u.city, u.course, u.tuition_fee_annual, u.living_cost_annual, u.total_estimated_cost,
                   u.scholarships, u.official_website, u.image_url, m.match_score, m.match_reason, m.is_shortlisted
            FROM university_matches m JOIN universities u ON u.id = m.university_id
            WHERE m.user_id = ? ORDER BY m.match_score DESC, m.id""", (user_id,))
        rows = [dict(r) for r in cur.fetchall()]
        cur.execute('SELECT university_id_str FROM user_favorites WHERE user_id = ?', (user_id,))
        favs = {str(r[0]) for r in cur.fetchall()}
    finally:
        conn.close()
    seen, out = set(), []
    for r in rows:
        key = _norm_name(r.get('university_name'))
        if key and key not in seen:
            seen.add(key)
            out.append({
                'id': str(r['university_id']), 'name': r['university_name'], 'country': r.get('country') or '', 'city': r.get('city') or '', 'course': r.get('course') or '',
                'match_score': round(float(r.get('match_score') or 0)), 'match_reason': r.get('match_reason') or '', 'partial': False,
                'tuition_fee': parse_cost_str(r.get('tuition_fee_annual')), 'living_cost': parse_cost_str(r.get('living_cost_annual')), 'total_cost': parse_cost_str(r.get('total_estimated_cost')),
                'scholarships': r.get('scholarships') or None, 'website': r.get('official_website') or '', 'image_url': r.get('image_url') or '',
                'is_favorite': str(r['university_id']) in favs, 'is_shortlisted': bool(r.get('is_shortlisted')), '_key': key})
    return out, favs


def all_matches(user_id):
    """Every university in the student's chosen countries, scored. Universities we hold records for are scored on seven factors;
    the rest on the three that open data can answer, and are marked partial."""
    ensure_matches(user_id)
    answers = get_onboarding_answers(user_id) or {}
    stored, favs = _stored_matches(user_id)
    seen = {m['_key'] for m in stored}
    live = []
    for code in _chosen_codes(answers):
        est = _cost_estimate(code)
        living = ((est or {}).get('living') or {}).get('amount')
        unis = [u for u in universe.country(code)['results'] if u['name'] and _norm_name(u['name']) not in seen]
        for u, score, reasons in matcher.rank_live(answers, unis, living):
            live.append({
                'id': u['id'], 'name': u['name'], 'country': u['country'] or '', 'city': u['city'] or '', 'course': '', 'match_score': round(score), 'match_reason': '; '.join(reasons), 'partial': True,
                'tuition_fee': None, 'living_cost': living, 'total_cost': None, 'scholarships': None, 'website': u['website'] or '', 'image_url': '',
                'is_favorite': u['id'] in favs, 'is_shortlisted': False, '_key': _norm_name(u['name'])})
    # records we hold are only relevant when their country was chosen (or when nothing was chosen)
    chosen_names = {c['name'].lower() for c in live_data.countries() if c['code'] in _chosen_codes(answers)}
    if chosen_names:
        stored = [m for m in stored if m['country'].lower() in chosen_names] or stored
    merged = stored + live
    merged.sort(key=lambda m: (-m['match_score'], m['partial'], m['name']))
    return merged



@app.route('/perfect-matches')
@login_required
def perfect_matches():
    user = get_user_by_id(session['user_id'])
    return render_template('perfect_matches_updated.html', username=user.get('username') if user else 'Student', user=user)

@app.route('/api/matches', methods=['GET'])
@login_required
def get_matches():
    """The signed-in person's matches across every university in their chosen countries: ?page=1&per_page=10&countries=Canada&sort_by=match_score|name|budget"""
    user_id = session['user_id']
    rows = all_matches(user_id)
    wanted = [c.strip().lower() for c in (request.args.get('countries') or '').split(',') if c.strip()]
    if wanted:
        rows = [m for m in rows if m['country'].lower() in wanted]
    sort_by = request.args.get('sort_by', 'match_score')
    if sort_by == 'name':
        rows = sorted(rows, key=lambda m: m['name'])
    elif sort_by == 'budget':
        rows = sorted(rows, key=lambda m: (m['total_cost'] if m['total_cost'] is not None else (m['living_cost'] if m['living_cost'] is not None else 1e12)))
    page = max(1, request.args.get('page', type=int, default=1))
    per_page = max(1, min(request.args.get('per_page', type=int, default=10), 100))
    total = len(rows)
    chunk = [{k: v for k, v in m.items() if k != '_key'} for m in rows[(page - 1) * per_page: page * per_page]]
    return jsonify({'matches': chunk, 'total': total, 'page': page, 'per_page': per_page, 'pages': (total + per_page - 1) // per_page,
                    'partial_count': sum(1 for m in rows if m['partial'])})


@app.route('/dashboard')
@login_required
def dashboard():
    user = get_user_by_id(session['user_id'])
    return render_template('dashboard_updated.html', user=user)

@app.route('/api/dashboard/overview', methods=['GET'])
@login_required
def dashboard_overview():
    """Everything the dashboard shows, in one call: the person's matches across every university in their chosen countries."""
    user_id = session['user_id']
    rows = all_matches(user_id)
    answers = get_onboarding_answers(user_id) or {}
    user = get_user_by_id(user_id) or {}
    codes = _chosen_codes(answers)
    names = {c['code']: c['name'] for c in live_data.countries()}
    by_country = {}
    for m in rows:
        by_country[m['country'].lower()] = by_country.get(m['country'].lower(), 0) + 1

    country_rows = []
    for code in codes[:6]:
        listed = (universe.country(code) or {}).get('total') or 0
        country_rows.append({'country': names.get(code, code), 'listed': listed, 'matched': by_country.get(names.get(code, code).lower(), 0),
                             'with_fees': sum(1 for m in rows if not m['partial'] and m['country'].lower() == names.get(code, code).lower())})

    def card(m):
        return {'id': m['id'], 'name': m['name'], 'country': m['country'], 'city': m['city'], 'course': m['course'], 'match_score': m['match_score'], 'match_reason': m['match_reason'],
                'partial': m['partial'], 'total_cost': m['total_cost'], 'living_cost': m['living_cost'], 'scholarships': bool(m['scholarships']), 'website': m['website'],
                'image_url': m['image_url'], 'is_favorite': m['is_favorite'], 'is_shortlisted': m['is_shortlisted']}

    saved = sum(1 for m in rows if m['is_favorite'])
    shortlisted = sum(1 for m in rows if m['is_shortlisted'])
    completed = bool(answers.get('completed'))
    return jsonify({
        'user': {'name': user.get('username') or 'there'},
        'profile': {'completed': completed, 'countries': answers.get('question_1_preferred_countries') or '', 'level': answers.get('question_2_study_level') or '',
                    'stream': answers.get('question_3_preferred_stream') or '', 'budget_max': answers.get('question_5_budget_max'), 'start': answers.get('question_12_start_date') or ''},
        'stats': {'matches': len(rows), 'strong': sum(1 for m in rows if m['match_score'] >= 80), 'favorites': saved, 'shortlisted': shortlisted,
                  'average_score': round(sum(m['match_score'] for m in rows) / len(rows)) if rows else 0,
                  'with_fees': sum(1 for m in rows if not m['partial'])},
        'top_matches': [card(m) for m in rows[:5]],
        'countries': country_rows,
        'next_steps': [
            {'done': completed, 'label': 'Finish your profile questions', 'href': '/onboarding'},
            {'done': saved > 0, 'label': 'Save a few universities you like', 'href': '/perfect-matches'},
            {'done': shortlisted > 0, 'label': 'Shortlist the ones you would apply to', 'href': '/favorites'},
            {'done': None, 'label': 'Compare costs side by side', 'href': '/fee-comparison'},
            {'done': None, 'label': 'Look for scholarships', 'href': '/scholarships'},
            {'done': None, 'label': 'Start your visa checklist', 'href': '/visa'},
        ],
    })

# ============ Other Dashboard Routes ============

@app.route('/cost-calculator')
@login_required
def cost_calculator():
    user = get_user_by_id(session['user_id'])
    return render_template('cost_calculator.html', user=user)

@app.route('/fee-comparison')
@login_required
def fee_comparison():
    user = get_user_by_id(session['user_id'])
    return render_template('fee_comparison.html', user=user)

@app.route('/location-explorer')
@login_required
def location_explorer():
    user = get_user_by_id(session['user_id'])
    ensure_matches(session['user_id'])
    picks, seen = [], set()
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT u.university_name, u.latitude, u.longitude FROM university_matches m JOIN universities u ON u.id = m.university_id
                       WHERE m.user_id = ? AND u.latitude IS NOT NULL AND u.longitude IS NOT NULL ORDER BY m.match_score DESC LIMIT 60""", (session['user_id'],))
        for r in cur.fetchall():
            name = (r[0] or '').strip()
            if name and name.lower() not in seen and len(picks) < 8:
                seen.add(name.lower())
                picks.append({'name': name, 'lat': r[1], 'lon': r[2]})
    finally:
        conn.close()
    return render_template('location_explorer.html', user=user, picks=picks)

@app.route('/map-explorer')
@login_required
def map_explorer():
    user = get_user_by_id(session['user_id'])
    return render_template('map_explorer.html', user=user)

@app.route('/universities')
@login_required
def universities_explorer():
    user = get_user_by_id(session['user_id'])
    # first screen is rendered with data already in the page, so nothing waits on a request
    init = {'countries': live_data.countries(), 'first': live_data.universities(per_page=20)}
    return render_template('university_explorer.html', user=user, init=init)

@app.route('/scholarships')
@login_required
def scholarships():
    user = get_user_by_id(session['user_id'])
    answers = get_onboarding_answers(session['user_id']) or {}
    aliases = {'usa': 'US', 'united states': 'US', 'us': 'US', 'america': 'US', 'uk': 'GB', 'united kingdom': 'GB', 'england': 'GB', 'uae': 'AE'}
    default_code = None
    for wanted in matcher._list(answers.get('question_1_preferred_countries')):
        default_code = aliases.get(wanted.lower()) or next((c['code'] for c in live_data.countries() if c['name'].lower() == wanted.lower()), None)
        if default_code:
            break
    return render_template('scholarship_finder.html', user=user, default_code=default_code)

@app.route('/profile')
@login_required
def profile():
    user = get_user_by_id(session['user_id'])
    return render_template('profile.html', user=user)

@app.route('/settings')
@login_required
def settings():
    user = get_user_by_id(session['user_id'])
    return render_template('settings.html', user=user)

@app.route('/favorites')
@login_required
def favorites():
    user = get_user_by_id(session['user_id'])
    return render_template('favorites.html', user=user)

_favorite_columns_ready = False


def ensure_favorite_columns():
    global _favorite_columns_ready
    if _favorite_columns_ready:
        return
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        for column, ddl in (('city', 'VARCHAR(120)'), ('country', 'VARCHAR(120)'), ('website', 'VARCHAR(255)')):
            try:
                cur.execute(f"SELECT {column} FROM user_favorites LIMIT 1")
                cur.fetchall()
            except Exception:
                cur.execute(f"ALTER TABLE user_favorites ADD COLUMN {column} {ddl}")
                conn.commit()
        _favorite_columns_ready = True
    finally:
        conn.close()


@app.route('/api/favorites', methods=['GET'])
@login_required
def get_favorites():
    """Saved universities, from any country. A saved university keeps its own name, place and website, so it never shows up blank."""
    ensure_favorite_columns()
    user_id = session['user_id']
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT university_id_str, university_name, city, country, website FROM user_favorites WHERE user_id = ? ORDER BY created_at DESC", (user_id,))
        saved = [dict(zip(('id', 'name', 'city', 'country', 'website'), r)) for r in cur.fetchall()]
        out, stale = [], []
        for f in saved:
            row = None
            if not re.fullmatch(r'I\d{3,12}', f['id']):
                cur.execute("SELECT * FROM universities WHERE university_id = ? LIMIT 1", (f['id'],))
                r = cur.fetchone()
                row = dict(r) if r else None
            name = (row or {}).get('university_name') or f['name']
            if not name:
                stale.append(f['id'])  # an old entry with nothing to show
                continue
            out.append({
                'id': f['id'], 'name': name, 'country': (row or {}).get('country') or f['country'] or '', 'city': (row or {}).get('city') or f['city'] or '',
                'tuition_fee': parse_cost_str((row or {}).get('tuition_fee_annual')), 'living_cost': parse_cost_str((row or {}).get('living_cost_annual')),
                'total_cost': parse_cost_str((row or {}).get('total_estimated_cost')), 'scholarships': (row or {}).get('scholarships'),
                'website': (row or {}).get('official_website') or f['website'] or '', 'image_url': (row or {}).get('image_url'), 'is_favorite': True,
            })
        for sid in stale:
            cur.execute("DELETE FROM user_favorites WHERE user_id = ? AND university_id_str = ?", (user_id, sid))
        if stale:
            conn.commit()
        return jsonify({'favorites': out, 'total': len(out)})
    finally:
        conn.close()


@app.route('/api/matches/<university_id>/favorite', methods=['POST'])
@app.route('/api/favorites/<university_id>', methods=['POST'])
@login_required
def toggle_favorite(university_id):
    """Save or unsave any university, by its table id or its OpenAlex id."""
    ensure_favorite_columns()
    user_id = session['user_id']
    uni = _find_university(str(university_id))
    if not uni:
        return jsonify({'error': 'We could not find that university'}), 404
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id FROM user_favorites WHERE user_id = ? AND university_id_str = ?", (user_id, str(university_id)))
        if cur.fetchone():
            cur.execute("DELETE FROM user_favorites WHERE user_id = ? AND university_id_str = ?", (user_id, str(university_id)))
            saved = False
        else:
            cur.execute("INSERT INTO user_favorites (user_id, university_id_str, university_name, city, country, website) VALUES (?, ?, ?, ?, ?, ?)",
                        (user_id, str(university_id), uni['name'], uni.get('city') or '', uni.get('country') or '', uni.get('website') or ''))
            saved = True
        conn.commit()
        return jsonify({'success': True, 'is_favorite': saved})
    finally:
        conn.close()


@app.route('/api/matches/<university_id>/shortlist', methods=['POST'])
@login_required
def toggle_shortlist(university_id):
    """Toggle shortlist status for a university"""
    user_id = session['user_id']
    
    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database connection error'}), 500
    
    try:
        cursor = conn.cursor()
        
        # First check if the university exists by university_id string
        cursor.execute('SELECT id FROM universities WHERE university_id = ?', (str(university_id),))
        uni_exists = cursor.fetchone()
        
        # If not found by id, try by university_id (for CSV compatibility)
        actual_db_id = university_id
        if not uni_exists:
            cursor.execute('SELECT id FROM universities WHERE university_id = ?', (str(university_id),))
            uni_exists = cursor.fetchone()
            if uni_exists:
                # Use the database id instead
                actual_db_id = uni_exists[0]
        
        if not uni_exists:
            cursor.close()
            conn.close()
            return jsonify({'error': 'University not found'}), 404
        
        # Check if match exists
        cursor.execute('''
            SELECT is_shortlisted FROM university_matches 
            WHERE user_id = ? AND university_id = ?
        ''', (user_id, actual_db_id))
        
        result = cursor.fetchone()
        
        if not result:
            # Match doesn't exist yet, create it with shortlisted status
            cursor.execute('''
                INSERT INTO university_matches (user_id, university_id, match_score, match_reason, is_shortlisted)
                VALUES (?, ?, 0, 'Added to shortlist', 1)
            ''', (user_id, actual_db_id))
            new_status = 1
        else:
            # Toggle the existing shortlist status
            current_status = result[0]
            new_status = 0 if current_status else 1
            
            cursor.execute('''
                UPDATE university_matches 
                SET is_shortlisted = ?, updated_at = CURRENT_TIMESTAMP
                WHERE user_id = ? AND university_id = ?
            ''', (new_status, user_id, actual_db_id))
        
        conn.commit()
        cursor.close()
        conn.close()
        
        return jsonify({
            'success': True,
            'is_shortlisted': bool(new_status)
        })
    
    except Exception as e:
        if conn:
            try:
                conn.close()
            except:
                pass
        return jsonify({'error': str(e)}), 500

# ============ Fee Comparison Tool ============

def _compare_one(uid):
    """One university's costs, from our records where we hold them, otherwise read live and estimated for its country."""
    uni = _find_university(uid)
    if not uni:
        return {'id': uid, 'name': 'Unknown university', 'error': 'We could not find this university'}
    rec = uni.get('record') or {}
    out = {'id': uid, 'name': uni['name'], 'country': uni.get('country'), 'city': uni.get('city'), 'website': uni.get('website'),
           'tuition_fee': None, 'living_cost': None, 'total_cost': None, 'tuition_source': '', 'living_source': '', 'scholarships': rec.get('scholarships')}
    if rec:
        out['tuition_fee'] = parse_cost_str(rec.get('tuition_fee_annual'))
        out['living_cost'] = parse_cost_str(rec.get('living_cost_annual'))
        out['total_cost'] = parse_cost_str(rec.get('total_estimated_cost'))
        out['tuition_source'] = out['living_source'] = 'University record'
    else:
        try:
            looked = fees.lookup(uni['name'], uni.get('country_code'), uni.get('website'), budget=7.0)
        except Exception:
            looked = {'items': []}
        usd = [i for i in looked.get('items', []) if i.get('currency') == 'USD' and i.get('amount')]
        if usd:
            out['tuition_fee'] = usd[0]['amount']
            out['tuition_source'] = usd[0].get('source') or 'University website'
        elif looked.get('tuition_free'):
            out['tuition_fee'] = 0
            out['tuition_source'] = 'Their website says tuition is free'
        est = _cost_estimate(uni.get('country_code') or '')
        if est and est.get('living'):
            out['living_cost'] = est['living']['amount']
            out['living_source'] = est['living']['source']
    if out['total_cost'] is None and (out['tuition_fee'] is not None or out['living_cost'] is not None):
        out['total_cost'] = (out['tuition_fee'] or 0) + (out['living_cost'] or 0)
    return out


@app.route('/api/fee-comparison', methods=['POST'])
@login_required
def compare_fees():
    """Compare costs between 2 to 4 universities from any country, by table id or OpenAlex id."""
    ids = [str(x) for x in ((request.get_json(silent=True) or {}).get('university_ids') or [])][:4]
    if len(ids) < 2:
        return jsonify({'error': 'Pick at least 2 universities to compare'}), 400
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=4) as pool:
        comparison = list(pool.map(_compare_one, ids))
    return jsonify({'comparison': comparison, 'success': True})


_places_cache = {}


@app.route('/api/places')
@login_required
def api_places():
    """Real places around a point: ?lat=..&lon=..&radius=1200&categories=restaurants,cafes,transport,health"""
    try:
        lat, lon = float(request.args['lat']), float(request.args['lon'])
    except (KeyError, ValueError):
        return jsonify({'error': 'Choose a university first'}), 400
    cats = [c for c in (request.args.get('categories') or '').split(',') if c] or None
    key = (round(lat, 3), round(lon, 3), request.args.get('radius', '1200'), tuple(sorted(cats or [])))
    hit = _places_cache.get(key)
    if hit and time.time() - hit[0] < 6 * 3600:
        return jsonify(hit[1])
    try:
        data = places.nearby(lat, lon, request.args.get('radius', 1200, type=int), cats)
    except Exception as exc:
        return jsonify({'error': str(exc)}), 503
    _places_cache[key] = (time.time(), data)
    return jsonify(data)


# ==================== Fees, looked up where universities publish them ====================
@app.route('/api/fees/lookup')
@login_required
def api_fee_lookup():
    """?uni_id=I185261750 (an OpenAlex id). Answers are stored for two weeks so a university's website is not hit twice."""
    uni_id = (request.args.get('uni_id') or '').strip()
    if not re.fullmatch(r'I\d{3,12}', uni_id):
        return jsonify({'error': 'Unknown university'}), 400
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("CREATE TABLE IF NOT EXISTS fee_lookups (university_ref VARCHAR(32) PRIMARY KEY, payload TEXT, fetched_at VARCHAR(32))")
        cur.execute("SELECT payload, fetched_at FROM fee_lookups WHERE university_ref = ?", (uni_id,))
        row = cur.fetchone()
        if row and (datetime.utcnow() - datetime.strptime(row[1], '%Y-%m-%d %H:%M:%S')).days < 14:
            return jsonify(json.loads(row[0]))
        uni = live_data.university(uni_id)
        if not uni:
            return jsonify({'error': 'Unknown university'}), 404
        result = fees.lookup(uni.get('name'), uni.get('country_code'), uni.get('website'))
        result['checked_at'] = datetime.utcnow().strftime('%Y-%m-%d')
        result['website'] = uni.get('website') or ''
        cur.execute("INSERT OR REPLACE INTO fee_lookups (university_ref, payload, fetched_at) VALUES (?, ?, ?)", (uni_id, json.dumps(result), datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')))
        conn.commit()
        return jsonify(result)
    finally:
        conn.close()



# ==================== A university's own pages: overview, photos, perks ====================
_uni_cache = {}


def _cached(key, fetch, ttl=24 * 3600):
    hit = _uni_cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    try:
        value = fetch()
    except Exception as exc:
        print(f"{key} failed: {exc}")
        return hit[1] if hit else None
    _uni_cache[key] = (time.time(), value)
    return value


def _find_university(uid):
    """Either an OpenAlex id (live, any country) or an id from the table that holds fees and scholarships."""
    if re.fullmatch(r'I\d{3,12}', uid):
        u = live_data.university(uid)
        if not u:
            return None
        return {'id': uid, 'live': True, 'name': u.get('name'), 'city': u.get('city') or '', 'country': u.get('country') or '', 'country_code': u.get('country_code'),
                'website': u.get('website') or '', 'lat': u.get('lat'), 'lon': u.get('lon'), 'papers': u.get('papers'), 'price_level': live_data.price_level(u.get('country_code')), 'record': None}
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM universities WHERE university_id = ? LIMIT 1", (uid,))
        row = cur.fetchone()
    finally:
        conn.close()
    if not row:
        return None
    r = dict(row)
    return {'id': uid, 'live': False, 'name': r.get('university_name'), 'city': r.get('city') or '', 'country': r.get('country') or '', 'country_code': None,
            'website': r.get('official_website') or '', 'lat': r.get('latitude'), 'lon': r.get('longitude'), 'record': r}


@app.route('/university/<uid>')
@app.route('/university/<uid>/<tab>')
@login_required
def university_page(uid, tab='overview'):
    if tab not in ('overview', 'gallery', 'perks', 'nearby'):
        return redirect(url_for('university_page', uid=uid))
    uni = _find_university(uid)
    if not uni:
        flash('We could not find that university', 'error')
        return redirect(url_for('dashboard'))
    user = get_user_by_id(session['user_id'])
    return render_template('university_detail.html', user=user, uni=uni, tab=tab)


@app.route('/api/university/<uid>/profile')
@login_required
def api_university_profile(uid):
    uni = _find_university(uid)
    if not uni:
        return jsonify({'error': 'Unknown university'}), 404
    wiki = _cached(f'wiki|{uni["name"]}', lambda: media.wikipedia(uni['name']))
    if wiki and re.search(r'logo|coat|arms|seal|crest|shield|emblem|wordmark', wiki.get('image') or '', re.I):
        wiki = {**wiki, 'image': None}  # a crest is not a photo of the place
    facts = _cached(f'facts|{(wiki or {}).get("wikidata")}', lambda: media.facts((wiki or {}).get('wikidata'))) if wiki else {}
    r = uni.pop('record', None)
    perks, costs = [], None
    if r:
        for label, key, icon in (('International student services', 'intl_services', 'fa-globe'), ('Accommodation', 'accommodation', 'fa-bed'), ('Airport pickup', 'airport_pickup', 'fa-plane-arrival'),
                                 ('Before you arrive', 'pre_arrival', 'fa-suitcase-rolling'), ('Scholarships', 'scholarships', 'fa-award')):
            if str(r.get(key) or '').strip():
                perks.append({'label': label, 'icon': icon, 'text': str(r.get(key)).strip()})
        costs = {'tuition': parse_cost_str(r.get('tuition_fee_annual')), 'living': parse_cost_str(r.get('living_cost_annual')), 'total': parse_cost_str(r.get('total_estimated_cost')),
                 'entry': {'Minimum grades': r.get('cgpa'), 'English': r.get('ielts'), 'SAT / GRE / GMAT': r.get('sat_gre_gmat'), 'Admission requirements': r.get('admission_req'),
                           'Intake deadline': r.get('deadline_sem1'), 'Academic calendar': r.get('academic_calendar'), 'Documents': r.get('documents_required')},
                 'about': {'Campus': r.get('campus_type'), 'Teaching language': r.get('medium'), 'Established': r.get('established')}}
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM user_favorites WHERE user_id = ? AND university_id_str = ?", (session['user_id'], uid))
        is_saved = cur.fetchone() is not None
    finally:
        conn.close()
    return jsonify({'university': uni, 'wikipedia': wiki, 'facts': facts, 'perks': perks, 'costs': costs, 'saved': is_saved})


@app.route('/api/university/<uid>/gallery')
@login_required
def api_university_gallery(uid):
    uni = _find_university(uid)
    if not uni:
        return jsonify({'error': 'Unknown university'}), 404
    photos = _cached(f'gallery|{uni["name"]}', lambda: media.gallery(uni['name']), 7 * 24 * 3600)
    if photos is None:
        return jsonify({'photos': [], 'error': 'The photo library did not answer. Try again in a minute.'}), 503
    return jsonify({'photos': photos, 'source': 'Wikimedia Commons'})



# ==================== Cost estimates built from data, not constants ====================
@app.route('/api/rates')
@login_required
def api_rates():
    return jsonify({'rates': live_data.rates()})


def _cost_estimate(code):
    """Tuition and living costs for a country, each with where it came from (None if the country is unknown)."""
    countries = {c['code']: c['name'] for c in live_data.countries()}
    name = countries.get(code)
    if not name:
        return None
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT country, tuition_fee_annual, living_cost_annual FROM universities")
        rows = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()
    by_name = {v.lower(): k for k, v in countries.items()}

    def median(values):
        v = sorted(x for x in values if x)
        return v[len(v) // 2] if v else None

    own = [r for r in rows if (r.get('country') or '').lower() == name.lower()]
    out = {'country': name, 'price_level': live_data.price_level(code), 'tuition': None, 'living': None, 'note': ''}
    t, l = median([parse_cost_str(r.get('tuition_fee_annual')) for r in own]), median([parse_cost_str(r.get('living_cost_annual')) for r in own])
    if t:
        out['tuition'] = {'amount': t, 'source': f'Median tuition across {len(own)} course records for {name} in our university data'}
    if l:
        out['living'] = {'amount': l, 'source': f'Median living costs across {len(own)} course records for {name} in our university data'}
    elif out['price_level']:
        implied = []
        for cname in {(r.get('country') or '') for r in rows}:
            pl = live_data.price_level(by_name.get(cname.lower()))
            m = median([parse_cost_str(r.get('living_cost_annual')) for r in rows if (r.get('country') or '') == cname])
            if pl and m:
                implied.append(m / (pl / 100.0))
        base = median(implied)
        if base:
            out['living'] = {'amount': round(base * out['price_level'] / 100.0, -2), 'source': f"Estimated: living costs in our records, scaled by {name}'s World Bank price level ({out['price_level']:.0f} where the US is 100)"}
            out['note'] = 'The living-cost figure is an estimate from price levels, not a published student budget. Replace it with the university\'s own figure if it gives one.'
    return out



_geo_cache = {}


@app.route('/api/cost-estimate')
@login_required
def api_cost_estimate():
    """?country=CA (ISO code). Tuition and living costs, each with where it came from.

    Where we hold university records for the country, the median of those records is used. Anywhere else, living costs are scaled from the
    records we do hold using the World Bank price level (US = 100), so a country with higher prices gets a higher estimate."""
    code = (request.args.get('country') or '').upper()
    out = _cost_estimate(code)
    if out is None:
        return jsonify({'error': 'Unknown country'}), 400
    return jsonify(out)


@app.route('/api/geocode')
@login_required
def api_geocode():
    """Find a place by name when a university has no coordinates on record: ?q=University of X, City, Country"""
    q = (request.args.get('q') or '').strip()[:200]
    if len(q) < 3:
        return jsonify({'error': 'Say what to look for'}), 400
    if q in _geo_cache:
        return jsonify(_geo_cache[q])
    import urllib.parse, urllib.request
    try:
        req = urllib.request.Request('https://nominatim.openstreetmap.org/search?' + urllib.parse.urlencode({'q': q, 'format': 'json', 'limit': 1}), headers={'User-Agent': 'UniCounsel/1.0 (student planning tool)'})
        rows = json.loads(urllib.request.urlopen(req, timeout=8).read())
    except Exception as exc:
        return jsonify({'error': f'The place search is busy ({exc})'}), 503
    out = {'lat': float(rows[0]['lat']), 'lon': float(rows[0]['lon']), 'label': rows[0].get('display_name')} if rows else {'error': 'No place found'}
    if rows:
        _geo_cache[q] = out
    return jsonify(out), (200 if rows else 404)



# ==================== Visa and documents ====================
def _ensure_visa_table(cur):
    cur.execute("CREATE TABLE IF NOT EXISTS visa_checklist (user_id INT, country VARCHAR(4), item_key VARCHAR(16), label TEXT, done INT DEFAULT 0, updated_at VARCHAR(32), PRIMARY KEY (user_id, country, item_key))")


@app.route('/visa')
@login_required
def visa_page():
    user = get_user_by_id(session['user_id'])
    answers = get_onboarding_answers(session['user_id']) or {}
    aliases = {'usa': 'US', 'united states': 'US', 'us': 'US', 'america': 'US', 'uk': 'GB', 'united kingdom': 'GB', 'england': 'GB', 'uae': 'AE'}
    codes = []
    for wanted in matcher._list(answers.get('question_1_preferred_countries')):
        code = aliases.get(wanted.lower()) or next((c['code'] for c in live_data.countries() if c['name'].lower() == wanted.lower()), None)
        if code and code not in codes:
            codes.append(code)
    return render_template('visa.html', user=user, chosen=codes)


@app.route('/api/visa/requirements')
@login_required
def api_visa_requirements():
    """?country=GB. Core documents (general), plus the country's own list read live from its immigration pages."""
    code = (request.args.get('country') or '').upper()
    if not re.fullmatch(r'[A-Z]{2}', code):
        return jsonify({'error': 'Choose a country'}), 400
    core = json.loads((Path(__file__).parent / 'data' / 'core_documents.json').read_text(encoding='utf-8'))
    live = _cached(f'visa|{code}', lambda: official.requirements(code), 12 * 3600) or {'found': False, 'groups': [], 'sources': [], 'note': 'The official pages could not be read just now.'}
    live['read_at'] = datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')
    return jsonify({'core': core, 'country': live, 'name': next((c['name'] for c in live_data.countries() if c['code'] == code), code)})


@app.route('/api/visa/checklist', methods=['GET', 'POST'])
@login_required
def api_visa_checklist():
    uid = session['user_id']
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        _ensure_visa_table(cur)
        if request.method == 'POST':
            data = request.get_json(silent=True) or {}
            code, label = (data.get('country') or '').upper(), (data.get('label') or '').strip()[:300]
            if not re.fullmatch(r'[A-Z]{2}', code) or not label:
                return jsonify({'error': 'Missing item'}), 400
            key = hashlib.sha1(label.lower().encode()).hexdigest()[:12]
            cur.execute("INSERT OR REPLACE INTO visa_checklist (user_id, country, item_key, label, done, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                        (uid, code, key, label, 1 if data.get('done') else 0, datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')))
            conn.commit()
            return jsonify({'ok': True, 'key': key})
        code = (request.args.get('country') or '').upper()
        cur.execute("SELECT item_key, done FROM visa_checklist WHERE user_id = ? AND country = ?", (uid, code))
        return jsonify({'done': [r[0] for r in cur.fetchall() if r[1]]})
    finally:
        conn.close()


@app.route('/api/country-fees')
@login_required
def api_country_fees():
    """?country=DE. What the country's official pages say about study costs, read live, plus the leading universities to look up."""
    code = (request.args.get('country') or '').upper()
    if not re.fullmatch(r'[A-Z]{2}', code):
        return jsonify({'error': 'Choose a country'}), 400
    official_costs = _cached(f'costs|{code}', lambda: official.study_costs(code), 12 * 3600) or {'found': False, 'items': [], 'sources': [], 'note': ''}
    top = live_data.universities(country=code, per_page=6, sort='research')
    return jsonify({'official': official_costs, 'universities': [{'id': u['id'], 'name': u['name'], 'city': u.get('city') or ''} for u in top.get('results', [])],
                    'price_level': live_data.price_level(code)})



@app.route('/api/profile/stats', methods=['GET'])
@login_required
def get_profile_stats():
    """Get user profile statistics"""
    user_id = session['user_id']
    
    # Get user data
    user = get_user_by_id(user_id)
    answers = get_onboarding_answers(user_id)
    
    conn = get_db_connection()
    
    # Count matches
    perfect_matches = 0
    if conn:
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM university_matches WHERE user_id = ?", (user_id,))
            count_result = cursor.fetchone()
            perfect_matches = count_result[0] if count_result else 0
            
            # Count favorites
            cursor.execute("SELECT COUNT(*) FROM user_favorites WHERE user_id = ?", (user_id,))
            favorites_count = cursor.fetchone()[0]
            
            # Count scholarships found (estimated based on matches with scholarships)
            cursor.execute('''
                SELECT COUNT(DISTINCT m.university_id) 
                FROM university_matches m
                JOIN universities u ON u.id = m.university_id
                WHERE m.user_id = ? AND u.scholarships IS NOT NULL AND u.scholarships != ''
            ''', (user_id,))
            scholarships_with_unis = cursor.fetchone()[0]
            
            cursor.close()
            conn.close()
        except Exception as e:
            print(f"Error getting profile stats from DB: {e}")
            favorites_count = 0
            scholarships_with_unis = 0
    else:
        favorites_count = 0
        scholarships_with_unis = 0
    
    # How complete the profile is: account details plus the twelve profile questions
    profile_complete = 0
    profile_items = 0

    if user:
        profile_items += 3
        profile_complete += sum(1 for key in ('username', 'email', 'first_name') if user.get(key))

    if answers:
        profile_items += 12
        profile_complete += 12

    profile_percentage = int((profile_complete / max(profile_items, 1)) * 100) if profile_items > 0 else 0

    return jsonify({
        'perfect_matches': perfect_matches,
        'saved_universities': favorites_count,
        'scholarships_found': scholarships_with_unis,
        'profile_complete': profile_percentage,
        'user_joined': user.get('created_at') if user else 'Just now'
    })


