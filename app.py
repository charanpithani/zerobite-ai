import os
import sqlite3
import hashlib
import secrets
import json
import re
from datetime import datetime, timedelta
from functools import wraps
from flask import Flask, request, jsonify, session, g, render_template_string
import requests
from flask_cors import CORS

# ==================== CONFIGURATION ====================
DATABASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'zerobite.db')
SECRET_KEY = os.environ.get('ZEROBITE_SECRET', secrets.token_hex(32))

HF_API_TOKEN = os.environ.get('HF_API_TOKEN', '').strip()
HF_MODEL_URL = os.environ.get('HF_MODEL_URL', 'https://api-inference.huggingface.co/models/mistralai/Mistral-7B-Instruct-v0.2')
HF_TIMEOUT = 15

MEALDB_BASE = 'https://www.themealdb.com/api/json/v1/1'

app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = os.environ.get('COOKIE_SECURE', 'true').lower() == 'true'
app.config['MAX_CONTENT_LENGTH'] = 5 * 1024 * 1024

# ==================== DB ====================
def get_db():
    if 'db' not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db

@app.teardown_appcontext
def close_db(exception):
    db = g.pop('db', None)
    if db is not None:
        db.close()

def init_db():
    db = sqlite3.connect(DATABASE)
    db.row_factory = sqlite3.Row
    db.executescript('''
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS pantry_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            quantity REAL NOT NULL,
            unit TEXT DEFAULT 'pcs',
            category TEXT DEFAULT 'Other',
            storage_location TEXT DEFAULT 'Pantry',
            purchase_date TEXT,
            expiry_date TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS recipes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            image TEXT,
            ingredients TEXT,
            instructions TEXT,
            cook_time TEXT,
            difficulty TEXT DEFAULT 'Medium',
            servings TEXT,
            nutrition TEXT,
            source TEXT DEFAULT 'local',
            external_id TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS favourite_recipes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            recipe_id INTEGER NOT NULL,
            created_at TEXT DEFAULT (datetime('now')),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
            FOREIGN KEY (recipe_id) REFERENCES recipes(id) ON DELETE CASCADE,
            UNIQUE(user_id, recipe_id)
        );
        CREATE TABLE IF NOT EXISTS meal_plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            day TEXT NOT NULL,
            meal_type TEXT NOT NULL,
            recipe_name TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now')),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
            UNIQUE(user_id, day, meal_type)
        );
        CREATE TABLE IF NOT EXISTS waste_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            item_name TEXT NOT NULL,
            quantity REAL,
            unit TEXT DEFAULT 'kg',
            reason TEXT,
            logged_at TEXT DEFAULT (datetime('now')),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS user_activities (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            activity_type TEXT NOT NULL,
            description TEXT NOT NULL,
            icon TEXT DEFAULT '📌',
            created_at TEXT DEFAULT (datetime('now')),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            message TEXT NOT NULL,
            is_read INTEGER DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now')),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_pantry_user ON pantry_items(user_id);
        CREATE INDEX IF NOT EXISTS idx_pantry_expiry ON pantry_items(expiry_date);
    ''')
    db.commit()
    db.close()

# ==================== AUTH ====================
def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    h = hashlib.sha256((salt + password).encode()).hexdigest()
    return f"{salt}${h}"

def verify_password(password: str, stored: str) -> bool:
    try:
        salt, h = stored.split('$', 1)
        return hashlib.sha256((salt + password).encode()).hexdigest() == h
    except Exception:
        return False

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            return jsonify({'error': 'Authentication required'}), 401
        return f(*args, **kwargs)
    return decorated

def get_current_user():
    if 'user_id' not in session:
        return None
    db = get_db()
    user = db.execute('SELECT id, name, email FROM users WHERE id = ?', (session['user_id'],)).fetchone()
    return dict(user) if user else None

def log_activity(user_id, activity_type, description, icon='📌'):
    db = get_db()
    db.execute(
        'INSERT INTO user_activities (user_id, activity_type, description, icon) VALUES (?, ?, ?, ?)',
        (user_id, activity_type, description, icon)
    )
    db.commit()

# ==================== VALIDATION ====================
def validate_email(email):
    return re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', email) is not None

def validate_pantry_item(data):
    errors = []
    if not data.get('name') or not str(data['name']).strip():
        errors.append('Ingredient name is required')
    try:
        qty = float(data.get('quantity', 0))
        if qty <= 0:
            errors.append('Quantity must be positive')
    except (ValueError, TypeError):
        errors.append('Invalid quantity')
    if not data.get('expiry_date'):
        errors.append('Expiry date is required')
    else:
        try:
            datetime.strptime(data['expiry_date'], '%Y-%m-%d')
        except ValueError:
            errors.append('Invalid expiry date format (YYYY-MM-DD)')
    return errors

# ==================== EXTERNAL API: THEMEALDB ====================
def search_themealdb(query: str) -> list:
    try:
        resp = requests.get(f"{MEALDB_BASE}/search.php", params={'s': query}, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        meals = data.get('meals') or []
        results = []
        for m in meals[:10]:
            ingredients = []
            for i in range(1, 21):
                ing = m.get(f'strIngredient{i}')
                measure = m.get(f'strMeasure{i}')
                if ing and ing.strip():
                    ingredients.append({'name': ing.strip(), 'measure': (measure or '').strip()})
            results.append({
                'id': 0,
                'external_id': f"mealdb_{m['idMeal']}",
                'name': m.get('strMeal', ''),
                'image': m.get('strMealThumb', ''),
                'ingredients': ingredients,
                'instructions': m.get('strInstructions', ''),
                'cook_time': '30 min',
                'difficulty': 'Medium',
                'servings': '2-4',
                'nutrition': None,
                'source': 'themealdb'
            })
        return results
    except Exception:
        return []

def search_themealdb_by_ingredient(ingredient: str) -> list:
    try:
        resp = requests.get(f"{MEALDB_BASE}/filter.php", params={'i': ingredient}, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        meals = data.get('meals') or []
        results = []
        for m in meals[:6]:
            results.append({
                'id': 0,
                'external_id': f"mealdb_{m['idMeal']}",
                'name': m.get('strMeal', ''),
                'image': m.get('strMealThumb', ''),
                'ingredients': [{'name': ingredient, 'measure': ''}],
                'instructions': 'Click to view full recipe on TheMealDB.',
                'cook_time': '30 min',
                'difficulty': 'Medium',
                'servings': '2-4',
                'nutrition': None,
                'source': 'themealdb'
            })
        return results
    except Exception:
        return []

# ==================== AI: HUGGING FACE ====================
def call_huggingface(prompt: str, max_tokens: int = 300) -> str:
    if not HF_API_TOKEN:
        return None
    headers = {'Authorization': f'Bearer {HF_API_TOKEN}'}
    payload = {
        'inputs': prompt,
        'parameters': {
            'max_new_tokens': max_tokens,
            'temperature': 0.7,
            'top_p': 0.9,
            'do_sample': True,
            'return_full_text': False
        }
    }
    try:
        resp = requests.post(HF_MODEL_URL, headers=headers, json=payload, timeout=HF_TIMEOUT)
        if resp.status_code == 200:
            result = resp.json()
            if isinstance(result, list) and result:
                return result[0].get('generated_text', '').strip()
            elif isinstance(result, dict) and 'generated_text' in result:
                return result['generated_text'].strip()
        return None
    except Exception:
        return None

# ==================== AI: RULE-BASED FALLBACK ====================
RECIPE_DB = {
    'tomato': ['Tomato Soup', 'Tomato Pasta', 'Bruschetta', 'Tomato Curry'],
    'potato': ['Potato Curry', 'Mashed Potatoes', 'Potato Wedges', 'Aloo Gobi'],
    'onion': ['Onion Soup', 'Caramelized Onions', 'Onion Rings', 'French Onion Soup'],
    'spinach': ['Spinach Stir-fry', 'Spinach Soup', 'Creamed Spinach', 'Spinach Salad'],
    'rice': ['Fried Rice', 'Rice Pudding', 'Rice Bowl', 'Vegetable Biryani'],
    'lentil': ['Lentil Soup', 'Dal Curry', 'Lentil Salad', 'Lentil Stew'],
    'banana': ['Banana Bread', 'Banana Smoothie', 'Banana Pancakes', 'Banana Muffins'],
    'milk': ['Milk Pudding', 'Smoothie', 'White Sauce', 'Ice Cream'],
    'egg': ['Omelette', 'Scrambled Eggs', 'Egg Fried Rice', 'Egg Curry'],
    'bread': ['Bread Pudding', 'Croutons', 'Sandwich', 'French Toast'],
    'carrot': ['Carrot Soup', 'Carrot Cake', 'Carrot Salad', 'Roasted Carrots'],
    'chicken': ['Chicken Curry', 'Roasted Chicken', 'Chicken Soup', 'Chicken Stir-fry'],
    'cheese': ['Grilled Cheese', 'Cheese Omelette', 'Cheese Pasta', 'Cheese Toast'],
    'yogurt': ['Yogurt Parfait', 'Smoothie', 'Raita', 'Yogurt Marinade'],
    'apple': ['Apple Pie', 'Apple Smoothie', 'Baked Apples', 'Apple Salad'],
}

PRESERVATION_TIPS = [
    "Store leafy greens wrapped in paper towels in an airtight container in the fridge.",
    "Keep bananas separate from other fruits — they release ethylene that speeds ripening.",
    "Freeze herbs in olive oil in ice cube trays for easy portioning later.",
    "Store potatoes and onions in a cool, dark, dry place — never in the fridge together.",
    "Wrap cheese in parchment paper then loosely in plastic to let it breathe.",
    "Keep tomatoes at room temperature until fully ripe, then refrigerate.",
    "Blanch and freeze vegetables before they spoil to extend shelf life by months.",
    "Use glass containers instead of plastic for better moisture control in the fridge.",
]

WASTE_TIPS = [
    "Plan meals before shopping to avoid buying items you won't use.",
    "Practice FIFO (First In, First Out) — move older items to the front of your pantry.",
    "Use vegetable scraps to make homemade stock — freeze until you have enough.",
    "Overripe fruits are perfect for smoothies, baking, or jams.",
    "Create a 'use it up' shelf in your fridge for items nearing expiry.",
    "Compost unavoidable food scraps instead of sending them to landfill.",
    "Portion leftovers into single-serving containers for easy future meals.",
    "Check your pantry before shopping — you may already have what you need.",
]

def rule_based_assistant(message: str, pantry_items: list = None) -> str:
    msg = message.lower().strip()
    found_ingredients = []
    for ing in RECIPE_DB:
        if ing in msg:
            found_ingredients.append(ing)
    if pantry_items:
        for item in pantry_items:
            name = (item.get('name') or '').lower()
            if name and name not in found_ingredients and name in RECIPE_DB:
                found_ingredients.append(name)

    if found_ingredients or any(k in msg for k in ['recipe', 'make', 'cook', 'ingredient']):
        if found_ingredients:
            suggestions = []
            for ing in found_ingredients[:6]:
                if ing in RECIPE_DB:
                    suggestions.extend(RECIPE_DB[ing][:2])
            unique = list(dict.fromkeys(suggestions))[:5]
            if unique:
                return (f"Based on your ingredients ({', '.join(found_ingredients[:6])}), here are recipe suggestions:\n\n"
                        + "\n".join(f"• {s}" for s in unique)
                        + "\n\nWould you like tips on preserving any of these ingredients?")
        return "Tell me what ingredients you have and I'll suggest recipes. For example: 'I have tomatoes, potatoes, onions, and spinach.'"

    if any(k in msg for k in ['preserv', 'storage', 'store', 'keep', 'last longer']):
        return "Here are some food preservation tips:\n\n" + "\n".join(f"• {t}" for t in PRESERVATION_TIPS[:5])

    if any(k in msg for k in ['waste', 'reduce', 'tips']):
        return "Practical food waste reduction tips:\n\n" + "\n".join(f"• {t}" for t in WASTE_TIPS[:5])

    if any(k in msg for k in ['expir', 'spoiled', 'old']):
        return ("To manage expiry:\n\n• Check your Pantry regularly for items nearing expiry\n"
                "• Prioritise those items in your next meal\n• Use FIFO (First In, First Out)\n"
                "• Freeze items you can't use in time\n\nThe Pantry section highlights expiring items automatically.")

    if any(k in msg for k in ['meal', 'plan', 'week']):
        return ("For meal planning:\n\n• Start by checking what's in your Pantry\n"
                "• Plan meals around ingredients closest to expiry\n• Use the Meal Planner in the Recipes section\n"
                "• Batch cook and freeze portions for busy days")

    if 'leftover' in msg:
        return ("Ways to use leftovers:\n\n• Transform rice into fried rice\n• Turn vegetables into soups or stir-fries\n"
                "• Use bread for croutons or bread pudding\n• Repurpose meat into sandwiches, salads, or wraps\n"
                "• Freeze portions you won't eat within 2 days")

    if 'banana' in msg and any(k in msg for k in ['ripe', 'overripe', 'brown']):
        return ("Overripe bananas are perfect for:\n\n• Banana bread or muffins\n• Smoothies (freeze first!)\n"
                "• Banana pancakes\n• Nice cream (blended frozen banana)\n• Banana pudding\n\n"
                "Don't throw them out — they're sweeter and better for baking!")

    return ("I'm your ZeroBite AI assistant. I can help with:\n\n• Recipe suggestions based on your ingredients\n"
            "• Food preservation and storage tips\n• Expiry management advice\n• Waste reduction strategies\n"
            "• Meal planning guidance\n\nTry: 'I have tomatoes, potatoes, and spinach. What can I make?'")

# ==================== AUTH ENDPOINTS ====================
@app.route('/api/register', methods=['POST'])
def register():
    data = request.get_json(silent=True) or {}
    name = str(data.get('name', '')).strip()
    email = str(data.get('email', '')).strip().lower()
    password = str(data.get('password', ''))

    if not name or len(name) < 2:
        return jsonify({'error': 'Name must be at least 2 characters'}), 400
    if not validate_email(email):
        return jsonify({'error': 'Invalid email address'}), 400
    if len(password) < 6:
        return jsonify({'error': 'Password must be at least 6 characters'}), 400

    db = get_db()
    if db.execute('SELECT id FROM users WHERE email = ?', (email,)).fetchone():
        return jsonify({'error': 'Email already registered'}), 409

    pw_hash = hash_password(password)
    try:
        cur = db.execute('INSERT INTO users (name, email, password_hash) VALUES (?, ?, ?)', (name, email, pw_hash))
        db.commit()
        user_id = cur.lastrowid
        session['user_id'] = user_id
        log_activity(user_id, 'account', f'Welcome to ZeroBite AI, {name}!', '🎉')
        return jsonify({'user': {'id': user_id, 'name': name, 'email': email}, 'message': 'Account created'}), 201
    except sqlite3.IntegrityError:
        return jsonify({'error': 'Email already registered'}), 409

@app.route('/api/login', methods=['POST'])
def login():
    data = request.get_json(silent=True) or {}
    email = str(data.get('email', '')).strip().lower()
    password = str(data.get('password', ''))
    if not email or not password:
        return jsonify({'error': 'Email and password required'}), 400
    db = get_db()
    user = db.execute('SELECT * FROM users WHERE email = ?', (email,)).fetchone()
    if not user or not verify_password(password, user['password_hash']):
        return jsonify({'error': 'Invalid email or password'}), 401
    session['user_id'] = user['id']
    log_activity(user['id'], 'login', 'Signed in to ZeroBite AI', '🔐')
    return jsonify({'user': {'id': user['id'], 'name': user['name'], 'email': user['email']}})

@app.route('/api/logout', methods=['POST'])
def logout():
    session.clear()
    return jsonify({'message': 'Logged out'})

@app.route('/api/me', methods=['GET'])
def me():
    user = get_current_user()
    return jsonify({'user': user})

# ==================== PANTRY ====================
@app.route('/api/pantry', methods=['GET'])
@login_required
def get_pantry():
    db = get_db()
    items = db.execute(
        'SELECT * FROM pantry_items WHERE user_id = ? ORDER BY expiry_date ASC',
        (session['user_id'],)
    ).fetchall()
    return jsonify({'items': [dict(i) for i in items]})

@app.route('/api/pantry', methods=['POST'])
@login_required
def add_pantry_item():
    data = request.get_json(silent=True) or {}
    errors = validate_pantry_item(data)
    if errors:
        return jsonify({'error': '; '.join(errors)}), 400
    db = get_db()
    cur = db.execute(
        '''INSERT INTO pantry_items (user_id, name, quantity, unit, category, storage_location, purchase_date, expiry_date)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
        (session['user_id'], data['name'].strip(), float(data['quantity']),
         data.get('unit', 'pcs'), data.get('category', 'Other'),
         data.get('storage_location', 'Pantry'), data.get('purchase_date'),
         data['expiry_date'])
    )
    db.commit()
    log_activity(session['user_id'], 'pantry_add', f'Added {data["name"]} to pantry', '📦')
    return jsonify({'id': cur.lastrowid, 'message': 'Item added'}), 201

@app.route('/api/pantry/<int:item_id>', methods=['PUT'])
@login_required
def update_pantry_item(item_id):
    data = request.get_json(silent=True) or {}
    errors = validate_pantry_item(data)
    if errors:
        return jsonify({'error': '; '.join(errors)}), 400
    db = get_db()
    existing = db.execute('SELECT id FROM pantry_items WHERE id = ? AND user_id = ?', (item_id, session['user_id'])).fetchone()
    if not existing:
        return jsonify({'error': 'Item not found'}), 404
    db.execute(
        '''UPDATE pantry_items SET name=?, quantity=?, unit=?, category=?, storage_location=?, purchase_date=?, expiry_date=?
           WHERE id=? AND user_id=?''',
        (data['name'].strip(), float(data['quantity']), data.get('unit', 'pcs'),
         data.get('category', 'Other'), data.get('storage_location', 'Pantry'),
         data.get('purchase_date'), data['expiry_date'], item_id, session['user_id'])
    )
    db.commit()
    log_activity(session['user_id'], 'pantry_update', f'Updated {data["name"]}', '✏️')
    return jsonify({'message': 'Item updated'})

@app.route('/api/pantry/<int:item_id>', methods=['DELETE'])
@login_required
def delete_pantry_item(item_id):
    db = get_db()
    item = db.execute('SELECT * FROM pantry_items WHERE id = ? AND user_id = ?', (item_id, session['user_id'])).fetchone()
    if not item:
        return jsonify({'error': 'Item not found'}), 404
    db.execute('DELETE FROM pantry_items WHERE id = ? AND user_id = ?', (item_id, session['user_id']))
    db.commit()
    log_activity(session['user_id'], 'pantry_delete', f'Removed {item["name"]} from pantry', '🗑️')
    return jsonify({'message': 'Item deleted'})

# ==================== AI ASSISTANT ====================
@app.route('/api/assistant/chat', methods=['POST'])
@login_required
def assistant_chat():
    data = request.get_json(silent=True) or {}
    message = str(data.get('message', '')).strip()
    if not message:
        return jsonify({'error': 'Message is required'}), 400
    if len(message) > 2000:
        return jsonify({'error': 'Message too long (max 2000 chars)'}), 400

    db = get_db()
    items = db.execute('SELECT name, quantity, unit, expiry_date, category FROM pantry_items WHERE user_id = ?', (session['user_id'],)).fetchall()
    pantry = [dict(i) for i in items]

    pantry_context = ''
    if pantry:
        pantry_context = '\nCurrent pantry items:\n' + '\n'.join(
            f"- {i['name']} ({i['quantity']} {i['unit']}), expires {i['expiry_date'] or 'unknown'}"
            for i in pantry[:15]
        )

    prompt = f"""You are ZeroBite AI, a helpful food waste reduction assistant. Answer concisely and practically.
User question: {message}{pantry_context}

Provide helpful advice about recipes, food preservation, expiry management, or waste reduction. Keep response under 200 words."""

    hf_response = call_huggingface(prompt, max_tokens=300)
    if hf_response and len(hf_response.strip()) > 10:
        response = hf_response.strip()
        source = 'huggingface'
    else:
        response = rule_based_assistant(message, pantry)
        source = 'rule_based'

    log_activity(session['user_id'], 'assistant', f'Asked: {message[:50]}...', '🤖')
    return jsonify({'response': response, 'source': source})

@app.route('/api/assistant/suggestions', methods=['GET'])
@login_required
def assistant_suggestions():
    db = get_db()
    items = db.execute(
        'SELECT * FROM pantry_items WHERE user_id = ? ORDER BY expiry_date ASC LIMIT 10',
        (session['user_id'],)
    ).fetchall()
    suggestions = []
    for i in items:
        if i['expiry_date']:
            try:
                exp = datetime.strptime(i['expiry_date'], '%Y-%m-%d').date()
                days = (exp - datetime.now().date()).days
                if 0 <= days <= 3:
                    suggestions.append({
                        'item': i['name'],
                        'days_until_expiry': days,
                        'tip': f"Use {i['name']} within {days} day(s) — consider adding it to your next meal."
                    })
            except Exception:
                pass
    return jsonify({'suggestions': suggestions[:5]})

# ==================== RECIPES ====================
@app.route('/api/recipes', methods=['GET'])
@login_required
def get_recipes():
    db = get_db()
    favs = db.execute('SELECT recipe_id FROM favourite_recipes WHERE user_id = ?', (session['user_id'],)).fetchall()
    fav_ids = {f['recipe_id'] for f in favs}
    recipes = db.execute('SELECT * FROM recipes ORDER BY created_at DESC LIMIT 50').fetchall()
    result = []
    for r in recipes:
        d = dict(r)
        d['is_favorite'] = r['id'] in fav_ids
        try:
            d['ingredients'] = json.loads(r['ingredients']) if r['ingredients'] else []
        except Exception:
            d['ingredients'] = []
        result.append(d)
    return jsonify({'recipes': result})

@app.route('/api/recipes/search', methods=['GET'])
@login_required
def search_recipes():
    q = request.args.get('q', '').strip()
    if not q:
        return jsonify({'recipes': []})

    results = search_themealdb(q)

    ingredients = [i.strip() for i in q.split(',') if i.strip()]
    for ing in ingredients[:3]:
        results.extend(search_themealdb_by_ingredient(ing))

    seen = set()
    unique = []
    for r in results:
        key = r['name'].lower()
        if key not in seen:
            seen.add(key)
            unique.append(r)

    if not unique:
        unique.extend(generate_local_recipes(ingredients))

    return jsonify({'recipes': unique[:20]})

def generate_local_recipes(ingredients: list) -> list:
    if not ingredients:
        return []
    results = []
    for ing in ingredients[:4]:
        key = ing.lower()
        for db_key, recipes in RECIPE_DB.items():
            if db_key in key or key in db_key:
                for r in recipes[:2]:
                    results.append({
                        'id': 0,
                        'name': r,
                        'image': '',
                        'ingredients': [{'name': ing, 'measure': 'as needed'}],
                        'instructions': f'A simple {r.lower()} using {ing}. Sauté onions, add {ing}, season to taste, and cook until done.',
                        'cook_time': '20-30 min',
                        'difficulty': 'Easy',
                        'servings': '2',
                        'nutrition': None,
                        'source': 'local_rule'
                    })
    return results[:6]

@app.route('/api/recipes/favourites', methods=['POST'])
@login_required
def toggle_favourite():
    data = request.get_json(silent=True) or {}
    recipe_id = data.get('recipe_id')
    if not recipe_id:
        return jsonify({'error': 'Recipe ID required'}), 400
    db = get_db()
    existing = db.execute(
        'SELECT id FROM favourite_recipes WHERE user_id = ? AND recipe_id = ?',
        (session['user_id'], recipe_id)
    ).fetchone()
    if existing:
        db.execute('DELETE FROM favourite_recipes WHERE id = ?', (existing['id'],))
        db.commit()
        return jsonify({'message': 'Removed from favourites', 'is_favorite': False})
    r = db.execute('SELECT id FROM recipes WHERE id = ?', (recipe_id,)).fetchone()
    if not r:
        return jsonify({'error': 'Recipe not found'}), 404
    db.execute('INSERT INTO favourite_recipes (user_id, recipe_id) VALUES (?, ?)', (session['user_id'], recipe_id))
    db.commit()
    log_activity(session['user_id'], 'favourite', 'Saved a recipe to favourites', '❤️')
    return jsonify({'message': 'Added to favourites', 'is_favorite': True})

# ==================== MEAL PLANNER ====================
@app.route('/api/meal-planner', methods=['GET'])
@login_required
def get_meal_planner():
    db = get_db()
    rows = db.execute('SELECT * FROM meal_plans WHERE user_id = ?', (session['user_id'],)).fetchall()
    plan = {f"{r['day']}_{r['meal_type']}": r['recipe_name'] for r in rows}
    return jsonify({'plan': plan})

@app.route('/api/meal-planner', methods=['POST'])
@login_required
def add_meal_plan():
    data = request.get_json(silent=True) or {}
    day = str(data.get('day', '')).strip()
    meal_type = str(data.get('meal_type', '')).strip()
    recipe_name = str(data.get('recipe_name', '')).strip()
    valid_days = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']
    valid_types = ['Breakfast', 'Lunch', 'Dinner']
    if day not in valid_days:
        return jsonify({'error': 'Invalid day'}), 400
    if meal_type not in valid_types:
        return jsonify({'error': 'Invalid meal type'}), 400
    if not recipe_name:
        return jsonify({'error': 'Recipe name required'}), 400
    db = get_db()
    db.execute(
        '''INSERT INTO meal_plans (user_id, day, meal_type, recipe_name) VALUES (?, ?, ?, ?)
           ON CONFLICT(user_id, day, meal_type) DO UPDATE SET recipe_name = excluded.recipe_name''',
        (session['user_id'], day, meal_type, recipe_name)
    )
    db.commit()
    log_activity(session['user_id'], 'meal_plan', f'Planned {recipe_name} for {day} {meal_type}', '📅')
    return jsonify({'message': 'Meal planned'})

# ==================== FOOD WASTE ====================
@app.route('/api/waste-log', methods=['POST'])
@login_required
def log_waste():
    data = request.get_json(silent=True) or {}
    name = str(data.get('item_name', '')).strip()
    if not name:
        return jsonify({'error': 'Item name required'}), 400
    db = get_db()
    db.execute(
        'INSERT INTO waste_logs (user_id, item_name, quantity, unit, reason) VALUES (?, ?, ?, ?, ?)',
        (session['user_id'], name, float(data.get('quantity', 0) or 0),
         data.get('unit', 'kg'), data.get('reason', ''))
    )
    db.commit()
    log_activity(session['user_id'], 'waste_log', f'Logged waste: {name}', '📝')
    return jsonify({'message': 'Waste logged'}), 201

@app.route('/api/waste-report', methods=['GET'])
@login_required
def waste_report():
    db = get_db()
    uid = session['user_id']
    items = db.execute('SELECT * FROM pantry_items WHERE user_id = ?', (uid,)).fetchall()
    logs = db.execute('SELECT * FROM waste_logs WHERE user_id = ?', (uid,)).fetchall()

    total_rescued = sum(i['quantity'] for i in items) * 0.3
    money_saved = total_rescued * 3.0
    co2_saved = total_rescued * 2.5
    water_saved = total_rescued * 1500

    weekly = [0.0] * 7
    for l in logs:
        try:
            d = datetime.strptime(l['logged_at'][:10], '%Y-%m-%d')
            weekly[d.weekday()] += l['quantity'] or 0
        except Exception:
            pass

    monthly = [total_rescued * 0.2, total_rescued * 0.25, total_rescued * 0.3, total_rescued * 0.25]

    return jsonify({
        'total_rescued': round(total_rescued, 2),
        'money_saved': round(money_saved, 2),
        'co2_saved': round(co2_saved, 2),
        'water_saved': round(water_saved, 0),
        'sustainability_score': min(100, int(50 + total_rescued * 5)),
        'total_items': len(items),
        'weekly_rescued': weekly,
        'monthly_waste_prevented': monthly
    })

# ==================== NOTIFICATIONS ====================
@app.route('/api/notifications', methods=['GET'])
@login_required
def get_notifications():
    db = get_db()
    rows = db.execute(
        'SELECT * FROM notifications WHERE user_id = ? ORDER BY created_at DESC LIMIT 20',
        (session['user_id'],)
    ).fetchall()
    return jsonify({'notifications': [dict(r) for r in rows]})

# ==================== FRONTEND ====================
@app.route('/')
def serve_index():
    index_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'index.html')
    if os.path.exists(index_path):
        with open(index_path, 'r', encoding='utf-8') as f:
            return render_template_string(f.read())
    return jsonify({'error': 'index.html not found. Place it in the same directory as app.py.'}), 404

# ==================== ERROR HANDLERS ====================
@app.errorhandler(404)
def not_found(e):
    return jsonify({'error': 'Endpoint not found'}), 404

@app.errorhandler(405)
def method_not_allowed(e):
    return jsonify({'error': 'Method not allowed'}), 405

@app.errorhandler(500)
def server_error(e):
    return jsonify({'error': 'Internal server error'}), 500

# ==================== RUN ====================
# Initialize the SQLite schema when the application module is loaded (also works with Gunicorn).
init_db()

if __name__ == '__main__':
    print("=" * 60)
    print("  ZeroBite AI — Single-Page Edition (Dashboard removed)")
    print("=" * 60)
    print(f"  Database: {DATABASE}")
    print(f"  Hugging Face: {'Configured' if HF_API_TOKEN else 'Not configured (rule-based fallback)'}")
    if not HF_API_TOKEN:
        print("  Optional: export HF_API_TOKEN='hf_...' for real AI replies")
    print("  Open http://127.0.0.1:5000")
    print("=" * 60)
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', 5000)), debug=False)
