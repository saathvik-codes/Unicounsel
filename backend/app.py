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
import json
import time
import re
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path
from authlib.integrations.flask_client import OAuth
from db_config import get_db_connection, create_database, create_tables
import matcher
from adapters import fees, media, official, places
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
        {'id': u['id'], 'name': u['name'], 'city': u.get('city') or '', 'country': u.get('country') or '', 'website': u.get('website') or '', 'papers': u.get('papers') or 0} for u in data.get('results', [])]})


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

@app.route('/perfect-matches')
@login_required
def perfect_matches():
    user = get_user_by_id(session['user_id'])
    return render_template('perfect_matches_updated.html', username=user.get('username') if user else 'Student', user=user)

@app.route('/api/matches', methods=['GET'])
@login_required
def get_matches():
    """The signed-in person's matches, best first"""
    user_id = session['user_id']
    ensure_matches(user_id)
    
    # Get filter parameters
    filter_countries = request.args.get('countries', '')
    filter_budget_min = request.args.get('budget_min', type=float, default=0)
    filter_budget_max = request.args.get('budget_max', type=float, default=1000000)
    sort_by = request.args.get('sort_by', 'match_score')
    page = request.args.get('page', type=int, default=1)
    per_page = 10
    
    conn = get_db_connection()
    
    # Try database first
    if conn:
        try:
            cursor = conn.cursor()
            # Check if user has matches
            cursor.execute("SELECT COUNT(*) FROM university_matches WHERE user_id = ?", (user_id,))
            count_result = cursor.fetchone()
            
            if count_result and count_result[0] > 0:
                # User has matches, return from database
                query = '''
                    SELECT u.*, m.match_score, m.match_reason, m.is_favorite, m.is_shortlisted
                    FROM universities u
                    JOIN university_matches m ON u.id = m.university_id
                    WHERE m.user_id = ?
                      AND m.id = (SELECT m2.id FROM university_matches m2 JOIN universities u2 ON u2.id = m2.university_id
                                  WHERE m2.user_id = m.user_id AND u2.university_name = u.university_name
                                  ORDER BY m2.match_score DESC, m2.id LIMIT 1)
                '''
                params = [user_id]
                
                # Apply filters
                if filter_countries:
                    countries = [c.strip() for c in filter_countries.split(',')]
                    placeholders = ', '.join(['?'] * len(countries))
                    query += f" AND u.country IN ({placeholders})"
                    params.extend(countries)
                
                # Sorting
                if sort_by == 'budget':
                    query += " ORDER BY CAST(u.total_estimated_cost AS REAL) ASC"
                elif sort_by == 'name':
                    query += " ORDER BY u.university_name ASC"
                else:
                    query += " ORDER BY m.match_score DESC"
                
                # Count
                count_query = query.replace(
                    'SELECT u.*, m.match_score, m.match_reason, m.is_favorite, m.is_shortlisted',
                    'SELECT COUNT(*) as count'
                )
                cursor.execute(count_query, params)
                total = cursor.fetchone()[0]
                
                # Paginate
                offset = (page - 1) * per_page
                query += f" LIMIT ? OFFSET ?"
                params.extend([per_page, offset])
                
                cursor.execute(query, params)
                matches_rows = cursor.fetchall()
                matches = [dict(row) for row in matches_rows]
                
                cursor.close()
                conn.close()
                
                # Format results
                results = []
                for match in matches:
                    results.append({
                        'id': match['id'],
                        'name': match.get('university_name') or 'University',
                        'country': match.get('country') or 'N/A',
                        'city': match.get('city') or 'N/A',
                        'match_score': float(match.get('match_score') or 0),
                        'match_reason': match.get('match_reason') or 'Good match',
                        'tuition_fee': parse_cost_str(match.get('tuition_fee_annual')),
                        'living_cost': parse_cost_str(match.get('living_cost_annual')),
                        'total_cost': parse_cost_str(match.get('total_estimated_cost')),
                        'scholarships': match.get('scholarships'),
                        'website': match.get('official_website'),
                        'course': match.get('course'),
                        'is_favorite': bool(match.get('is_favorite') or 0),
                        'is_shortlisted': bool(match.get('is_shortlisted') or 0),
                        'image_url': match.get('image_url')
                    })
                
                return jsonify({
                    'matches': results,
                    'total': total,
                    'page': page,
                    'per_page': per_page,
                    'pages': (total + per_page - 1) // per_page
                })
        except Exception as e:
            print(f"Database error in get_matches: {e}")
            if conn:
                try:
                    conn.close()
                except:
                    pass
    
    return jsonify({'matches': [], 'total': 0, 'page': 1, 'per_page': per_page, 'pages': 0})


@app.route('/dashboard')
@login_required
def dashboard():
    user = get_user_by_id(session['user_id'])
    return render_template('dashboard_updated.html', user=user)

@app.route('/api/dashboard/overview', methods=['GET'])
@login_required
def dashboard_overview():
    """Everything the dashboard shows, in one call, from the signed-in person's own matches and answers.

    One row per university: the same university can match through several courses, so the best-scoring course stands for it.
    """
    user_id = session['user_id']
    ensure_matches(user_id)
    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'The database is not reachable right now'}), 503
    try:
        cur = conn.cursor()
        cur.execute('''
            SELECT u.university_id, u.university_name, u.country, u.city, u.course, u.tuition_fee_annual, u.living_cost_annual,
                   u.total_estimated_cost, u.scholarships, u.official_website, u.image_url,
                   m.match_score, m.match_reason, m.is_shortlisted
            FROM university_matches m JOIN universities u ON u.id = m.university_id
            WHERE m.user_id = ?
            ORDER BY m.match_score DESC, m.id
        ''', (user_id,))
        rows = [dict(r) for r in cur.fetchall()]
        cur.execute('SELECT university_id_str FROM user_favorites WHERE user_id = ?', (user_id,))
        favorite_ids = {str(r[0]) for r in cur.fetchall()}
        cur.execute("SELECT DISTINCT country FROM universities WHERE country IS NOT NULL AND country <> ''")
        covered = sorted(str(r[0]) for r in cur.fetchall())
        cur.close()
    finally:
        conn.close()

    seen, unique = set(), []
    for r in rows:
        key = (r.get('university_name') or '').strip().lower()
        if key and key not in seen:
            seen.add(key)
            unique.append(r)

    def card(r):
        return {
            'id': str(r.get('university_id') or ''),
            'name': r.get('university_name') or 'University',
            'country': r.get('country') or '',
            'city': r.get('city') or '',
            'course': r.get('course') or '',
            'match_score': round(float(r.get('match_score') or 0)),
            'match_reason': r.get('match_reason') or '',
            'total_cost': parse_cost_str(r.get('total_estimated_cost')),
            'tuition_fee': parse_cost_str(r.get('tuition_fee_annual')),
            'scholarships': bool(str(r.get('scholarships') or '').strip()),
            'website': r.get('official_website') or '',
            'image_url': r.get('image_url') or '',
            'is_favorite': str(r.get('university_id') or '') in favorite_ids,
            'is_shortlisted': bool(r.get('is_shortlisted')),
        }

    by_country = {}
    for r in unique:
        by_country[r.get('country') or 'Other'] = by_country.get(r.get('country') or 'Other', 0) + 1
    answers = get_onboarding_answers(user_id) or {}
    # Countries we hold fees and scholarships for are matched above. For the rest, list leading universities live from OpenAlex.
    aliases = {'usa': 'US', 'united states': 'US', 'us': 'US', 'america': 'US', 'uk': 'GB', 'united kingdom': 'GB', 'england': 'GB', 'uae': 'AE'}
    live_countries = live_data.countries()
    live_picks = []
    for wanted in [c for c in matcher._list(answers.get('question_1_preferred_countries')) if c.lower() not in {x.lower() for x in covered}][:4]:
        code = aliases.get(wanted.lower()) or next((c['code'] for c in live_countries if c['name'].lower() == wanted.lower()), None)
        found = live_data.universities(country=code, per_page=6) if code else None
        if found and found.get('results'):
            live_picks.append({'country': wanted, 'code': code, 'total': found.get('total', 0), 'price_level': found['results'][0].get('price_level'),
                               'universities': [{'id': u.get('id'), 'name': u.get('name'), 'city': u.get('city') or '', 'website': u.get('website') or '', 'papers': u.get('papers') or 0} for u in found['results']]})
    # One row per country the person cares about: how many universities exist there (live) and how many we hold fees for
    chosen = matcher._list(answers.get('question_1_preferred_countries')) or list(by_country)
    country_rows = []
    for name in chosen[:6]:
        code = aliases.get(name.lower()) or next((c['code'] for c in live_countries if c['name'].lower() == name.lower()), None)
        listed = (live_data.universities(country=code, per_page=1) or {}).get('total') if code else None
        costed = next((v for k, v in by_country.items() if k.lower() == name.lower()), 0)
        country_rows.append({'country': name, 'listed': listed or 0, 'with_fees': costed})
    user = get_user_by_id(user_id) or {}
    favorites, shortlisted = len(favorite_ids), sum(1 for r in unique if r.get('is_shortlisted'))
    strong = sum(1 for r in unique if float(r.get('match_score') or 0) >= 80)
    completed = bool(answers.get('completed'))
    return jsonify({
        'user': {'name': user.get('username') or 'there'},
        'profile': {
            'completed': completed,
            'countries': answers.get('question_1_preferred_countries') or '',
            'level': answers.get('question_2_study_level') or '',
            'stream': answers.get('question_3_preferred_stream') or '',
            'budget_max': answers.get('question_5_budget_max'),
            'start': answers.get('question_12_start_date') or '',
        },
        'stats': {
            'matches': len(unique), 'strong': strong, 'favorites': favorites, 'shortlisted': shortlisted,
            'average_score': round(sum(float(r.get('match_score') or 0) for r in unique) / len(unique)) if unique else 0,
            'with_scholarships': sum(1 for r in unique if str(r.get('scholarships') or '').strip()),
        },
        'coverage': {'countries': covered, 'missing': [c for c in matcher._list(answers.get('question_1_preferred_countries')) if c.lower() not in {x.lower() for x in covered}]},
        'live_countries': live_picks,
        'top_matches': [card(r) for r in unique[:5]],
        'countries': country_rows,
        'next_steps': [
            {'done': completed, 'label': 'Finish your profile questions', 'href': '/onboarding'},
            {'done': favorites > 0, 'label': 'Save a few universities you like', 'href': '/perfect-matches'},
            {'done': shortlisted > 0, 'label': 'Shortlist the ones you would apply to', 'href': '/favorites'},
            {'done': None, 'label': 'Compare fees across your shortlist', 'href': '/fee-comparison'},
            {'done': None, 'label': 'Check scholarships you qualify for', 'href': '/scholarships'},
            {'done': None, 'label': 'See what is around your campus', 'href': '/location-explorer'},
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

@app.route('/api/favorites', methods=['GET'])
@login_required
def get_favorites():
    """Get user's favorited universities from user_favorites table with the university store"""
    user_id = session['user_id']
    
    conn = get_db_connection()
    if not conn:
        return jsonify({'favorites': [], 'total': 0})
    
    try:
        cursor = conn.cursor()
        
        # Get favorited university IDs from user_favorites
        cursor.execute('''
            SELECT university_id_str, university_name 
            FROM user_favorites 
            WHERE user_id = ?
            ORDER BY created_at DESC
        ''', (user_id,))
        
        favorite_rows = cursor.fetchall()
        
        if not favorite_rows or len(favorite_rows) == 0:
            cursor.close()
            conn.close()
            return jsonify({'favorites': [], 'total': 0})
        
        favorites = []
        
        # Get university details for each favorited university
        for fav in favorite_rows:
            uni_id_str = fav[0]
            uni_name = fav[1]
            
            # Try to get from database first
            cursor.execute('''
                SELECT * FROM universities WHERE university_id = ?
            ''', (uni_id_str,))
            uni_row = cursor.fetchone()
            
            if uni_row:
                uni = dict(uni_row)
            else:
                # Fallback to CSV
                all_unis = uni_store.get_all_universities()
                uni = None
                for u in all_unis:
                    if u.get('university_id') == uni_id_str:
                        uni = u
                        break
                
                if not uni:
                    # Can't find university, use minimal info
                    uni = {
                        'university_id': uni_id_str,
                        'university_name': uni_name,
                        'country': 'N/A',
                        'city': 'N/A'
                    }
            
            favorites.append({
                'id': uni.get('university_id') or uni_id_str,
                'name': uni.get('university_name') or uni_name,
                'country': uni.get('country') or 'N/A',
                'city': uni.get('city') or 'N/A',
                'tuition_fee': parse_cost_str(uni.get('tuition_fee_annual')),
                'living_cost': parse_cost_str(uni.get('living_cost_annual')),
                'total_cost': parse_cost_str(uni.get('total_estimated_cost')),
                'scholarships': uni.get('scholarships'),
                'website': uni.get('official_website'),
                'course': uni.get('course'),
                'image_url': uni.get('image_url'),
                'is_favorite': True
            })
        
        cursor.close()
        conn.close()
        
        return jsonify({
            'favorites': favorites,
            'total': len(favorites)
        })
        
    except Exception as e:
        import traceback
        traceback.print_exc()
        print(f"Error in get_favorites: {str(e)}")
        if conn:
            try:
                conn.close()
            except:
                pass
        return jsonify({'favorites': [], 'total': 0, 'error': str(e)})

@app.route('/api/matches/<university_id>/favorite', methods=['POST'])
@login_required
def toggle_favorite(university_id):
    """Toggle favorite status for a university"""
    user_id = session['user_id']
    print(f"Toggle favorite called: user_id={user_id}, university_id={university_id}")
    
    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database connection error'}), 500
    
    try:
        cursor = conn.cursor()
        
        # Get university name for storing
        university_name = None
        cursor.execute('SELECT university_name FROM universities WHERE university_id = ?', (str(university_id),))
        uni = cursor.fetchone()
        if uni:
            university_name = uni[0]
        else:
            # Try from CSV if not in DB
            all_unis = uni_store.get_all_universities()
            for u in all_unis:
                if u.get('university_id') == str(university_id):
                    university_name = u.get('university_name')
                    break
        
        # Check if already favorited in user_favorites table
        cursor.execute('''
            SELECT id FROM user_favorites 
            WHERE user_id = ? AND university_id_str = ?
        ''', (user_id, str(university_id)))
        
        result = cursor.fetchone()
        
        if result:
            # Already favorited, remove it
            cursor.execute('''
                DELETE FROM user_favorites 
                WHERE user_id = ? AND university_id_str = ?
            ''', (user_id, str(university_id)))
            new_status = False
            print(f"Removed from favorites: user_id={user_id}, university_id={university_id}")
        else:
            # Not favorited, add it
            cursor.execute('''
                INSERT INTO user_favorites (user_id, university_id_str, university_name)
                VALUES (?, ?, ?)
            ''', (user_id, str(university_id), university_name))
            new_status = True
            print(f"Added to favorites: user_id={user_id}, university_id={university_id}")
        
        conn.commit()
        cursor.close()
        conn.close()
        
        return jsonify({
            'success': True,
            'is_favorite': bool(new_status)
        })
    
    except Exception as e:
        import traceback
        traceback.print_exc()
        print(f"Error in toggle_favorite: {str(e)}")
        if conn:
            try:
                conn.close()
            except:
                pass
        return jsonify({'error': str(e)}), 500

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

@app.route('/api/fee-comparison', methods=['POST'])
@login_required
def compare_fees():
    """Compare fees between selected universities"""
    user_id = session['user_id']
    data = request.get_json()
    university_ids = data.get('university_ids', [])
    
    if not university_ids or len(university_ids) < 2:
        return jsonify({'error': 'Please select at least 2 universities to compare'}), 400
    
    universities = []
    conn = get_db_connection()
    
    # Get university details
    for uni_id in university_ids:
        if conn:
            try:
                cursor = conn.cursor()
                cursor.execute('SELECT * FROM universities WHERE university_id = ?', (str(uni_id),))
                uni_row = cursor.fetchone()
                if uni_row:
                    universities.append(dict(uni_row))
                cursor.close()
            except:
                pass
        
        # Fallback to CSV
        if not universities or len(universities) < len(university_ids):
            all_unis = uni_store.get_all_universities()
            for u in all_unis:
                if u.get('university_id') == str(uni_id):
                    universities.append(u)
                    break
    
    if conn:
        conn.close()
    
    # Calculate comparison data
    comparison = []
    for uni in universities:
        tuition = parse_cost_str(uni.get('tuition_fee_annual'))
        living = parse_cost_str(uni.get('living_cost_annual'))
        total = parse_cost_str(uni.get('total_estimated_cost'))
        
        comparison.append({
            'id': uni.get('university_id'),
            'name': uni.get('university_name'),
            'country': uni.get('country'),
            'city': uni.get('city'),
            'tuition_fee': tuition,
            'living_cost': living,
            'total_cost': total or ((tuition or 0) + (living or 0)),
            'scholarships': uni.get('scholarships'),
            'program_level': uni.get('program_level'),
            'course': uni.get('course')
        })
    
    # Save comparison
    conn = get_db_connection()
    if conn:
        try:
            cursor = conn.cursor()
            cursor.execute('''
                INSERT INTO fee_comparisons (user_id, university_ids, comparison_data)
                VALUES (?, ?, ?)
            ''', (user_id, json.dumps(university_ids), json.dumps(comparison)))
            conn.commit()
            cursor.close()
        except Exception as e:
            print(f"Error saving comparison: {e}")
        finally:
            conn.close()
    
    return jsonify({'comparison': comparison, 'success': True})

# ============ Visa Probability Calculator ============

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
    return jsonify({'university': uni, 'wikipedia': wiki, 'facts': facts, 'perks': perks, 'costs': costs})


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


@app.route('/api/cost-estimate')
@login_required
def api_cost_estimate():
    """?country=CA (ISO code). Tuition and living costs, each with where it came from.

    Where we hold university records for the country, the median of those records is used. Anywhere else, living costs are scaled from the
    records we do hold using the World Bank price level (US = 100), so a country with higher prices gets a higher estimate."""
    code = (request.args.get('country') or '').upper()
    countries = {c['code']: c['name'] for c in live_data.countries()}
    name = countries.get(code)
    if not name:
        return jsonify({'error': 'Unknown country'}), 400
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
    return jsonify(out)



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


