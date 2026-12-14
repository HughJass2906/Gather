#!/usr/bin/env python3
"""Small self-hosted Gather chat service. Python 3.10+, standard library only."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess, sys
from threading import Thread
from urllib.parse import urlparse, unquote
import base64, binascii, hashlib, hmac, json, os, re, secrets, sqlite3, time
import urllib.error, urllib.request

FROZEN = bool(getattr(sys, 'frozen', False))
ROOT = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent))
if FROZEN:
    APP_DATA_DIR=Path(os.environ.get('GATHER_APP_DIR',str(Path(os.environ.get('LOCALAPPDATA', str(Path.home() / 'AppData' / 'Local'))) / 'GatherChat')))
    DATA_DIR=Path(os.environ.get('GATHER_DATA_DIR',str(Path(sys.executable).resolve().parent)))
else:
    DATA_DIR=Path(os.environ.get('GATHER_DATA_DIR',str(Path(__file__).resolve().parent)))
    APP_DATA_DIR=Path(os.environ.get('GATHER_APP_DIR',str(DATA_DIR)))
DATA_DIR.mkdir(parents=True, exist_ok=True)
APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / 'gather.sqlite3'
AVATAR_DIR = DATA_DIR / 'avatars'
DESKTOP_CONFIG = APP_DATA_DIR / 'desktop.json'
PORT = int(os.environ.get('PORT', os.environ.get('GATHER_PORT', '8080')))

SCHEMA = '''
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE, password_hash TEXT NOT NULL, salt BLOB NOT NULL, profile TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, last_seen INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS servers(id TEXT PRIMARY KEY, name TEXT NOT NULL, about TEXT NOT NULL DEFAULT '', owner_id INTEGER NOT NULL REFERENCES users(id));
CREATE TABLE IF NOT EXISTS server_members(server_id TEXT NOT NULL REFERENCES servers(id) ON DELETE CASCADE, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, joined_at INTEGER NOT NULL, PRIMARY KEY(server_id,user_id));
CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY, server_id TEXT NOT NULL REFERENCES servers(id) ON DELETE CASCADE, name TEXT NOT NULL, UNIQUE(server_id,name));
CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE, user_id INTEGER NOT NULL REFERENCES users(id), body TEXT NOT NULL, created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS invites(code TEXT PRIMARY KEY, server_id TEXT NOT NULL REFERENCES servers(id) ON DELETE CASCADE, created_by INTEGER NOT NULL REFERENCES users(id), created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS friend_requests(from_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, to_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, created_at INTEGER NOT NULL, PRIMARY KEY(from_id,to_id));
CREATE TABLE IF NOT EXISTS friends(user_a INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, user_b INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, created_at INTEGER NOT NULL, PRIMARY KEY(user_a,user_b));
CREATE TABLE IF NOT EXISTS dm_messages(id INTEGER PRIMARY KEY, from_id INTEGER NOT NULL REFERENCES users(id), to_id INTEGER NOT NULL REFERENCES users(id), body TEXT NOT NULL, created_at INTEGER NOT NULL);
'''

class ClosingConnection(sqlite3.Connection):
    def __exit__(self, typ, value, tb):
        try:
            self.commit() if typ is None else self.rollback()
        finally:
            self.close()

def connect():
    c = sqlite3.connect(DB_PATH, timeout=20, factory=ClosingConnection)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA foreign_keys=ON')
    return c

def init_db():
    with connect() as c: c.executescript(SCHEMA)

def read_desktop_config():
    try: return json.loads(DESKTOP_CONFIG.read_text(encoding='utf-8'))
    except (OSError,ValueError): return {}

def is_configured_local_port(port):
    parsed=urlparse(read_desktop_config().get('url',''))
    try:configured_port=parsed.port or 80
    except ValueError:return False
    return parsed.scheme=='http' and parsed.hostname in ('localhost','127.0.0.1') and parsed.path in ('','/') and not parsed.query and not parsed.fragment and configured_port==port

def write_desktop_config(config):
    APP_DATA_DIR.mkdir(parents=True,exist_ok=True)
    DESKTOP_CONFIG.write_text(json.dumps(config),encoding='utf-8')

def local_health_url(port):
    return f'http://127.0.0.1:{port}/health'

def local_server_is_running(port):
    try:
        with urllib.request.urlopen(local_health_url(port),timeout=0.5) as response:
            return response.status==200
    except (OSError,urllib.error.URLError):
        return False

def ensure_local_server(port):
    if local_server_is_running(port):return True
    flags=getattr(subprocess,'CREATE_NO_WINDOW',0)
    try:
        subprocess.Popen([sys.executable,'--background-server',str(port)],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=flags,close_fds=True)
    except OSError:
        return False
    deadline=time.monotonic()+15
    while time.monotonic()<deadline:
        if local_server_is_running(port):return True
        time.sleep(0.2)
    return False

class GatherHTTPServer(ThreadingHTTPServer):
    def __init__(self, address, handler):
        self.last_activity=time.monotonic()
        super().__init__(address,handler)

def pack(row): return dict(row) if row else None

def decode_avatar(value):
    match=re.fullmatch(r'data:image/(png|jpeg|gif|webp);base64,([A-Za-z0-9+/=]+)',str(value or ''))
    if not match: raise ValueError('Upload a PNG, JPEG, GIF, or WebP image')
    try: image=base64.b64decode(match.group(2),validate=True)
    except binascii.Error: raise ValueError('The uploaded image could not be read')
    if len(image)>2*1024*1024: raise ValueError('Profile images must be 2 MB or smaller')
    kind=match.group(1)
    valid=(kind=='png' and image.startswith(b'\x89PNG\r\n\x1a\n')) or (kind=='jpeg' and image.startswith(b'\xff\xd8\xff')) or (kind=='gif' and image.startswith((b'GIF87a',b'GIF89a'))) or (kind=='webp' and image.startswith(b'RIFF') and image[8:12]==b'WEBP')
    if not valid: raise ValueError('That file does not appear to be a valid image')
    return image,kind

def clean_profile(raw):
    raw = raw if isinstance(raw, dict) else {}
    name = str(raw.get('name', ''))[:32].strip() or 'You'
    status = raw.get('status', 'Online')
    if status not in ('Online','Away','Do Not Disturb','Invisible'): status = 'Online'
    avatar=str(raw.get('avatar','')).strip()
    if avatar.startswith('data:'): raise ValueError('Upload the image using the profile picture picker')
    avatar=avatar[:1000]
    return {'name':name,'status':status,'about':str(raw.get('about',''))[:160], 'avatar':avatar}

class Handler(BaseHTTPRequestHandler):
    server_version = 'Gather/1.0'
    def log_message(self, fmt, *args): print('%s - %s' % (self.address_string(), fmt % args))
    def handle_one_request(self):
        self.server.last_activity=time.monotonic()
        super().handle_one_request()
    def send_json(self, status, obj, headers=None):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status); self.send_header('Content-Type','application/json; charset=utf-8'); self.send_header('Content-Length',str(len(data))); self.send_header('Cache-Control','no-store')
        for k,v in (headers or {}).items(): self.send_header(k,v)
        self.end_headers(); self.wfile.write(data)
    def body(self):
        n = int(self.headers.get('Content-Length','0'))
        if n > 4*1024*1024: raise ValueError('Request is too large')
        return json.loads(self.rfile.read(n) or b'{}')
    def cookie(self, token, clear=False):
        age = 0 if clear else 60*60*24*30
        secure = '; Secure' if self.headers.get('X-Forwarded-Proto') == 'https' else ''
        return {'Set-Cookie':f'gather_session={"" if clear else token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={age}{secure}'}
    def user_id(self):
        raw = self.headers.get('Cookie','')
        token = next((p.split('=',1)[1] for p in raw.split('; ') if p.startswith('gather_session=')),None)
        if not token: return None
        with connect() as c:
            row = c.execute('SELECT user_id FROM sessions WHERE token=? AND last_seen>?',(token,int(time.time())-60*60*24*30)).fetchone()
            if row: c.execute('UPDATE sessions SET last_seen=? WHERE token=?',(int(time.time()),token)); return row['user_id']
        return None
    def require_user(self):
        uid=self.user_id()
        if not uid: self.send_json(401,{'error':'Please sign in'}); return None
        return uid
    def do_GET(self):
        path=urlparse(self.path).path
        if path=='/' or path=='/index.html':
            local_app=FROZEN and is_configured_local_port(self.server.server_address[1])
            filename='index.html' if not FROZEN or local_app else 'desktop-setup.html'
            try: data=(ROOT/filename).read_bytes()
            except OSError: self.send_error(404); return
            self.send_response(200);self.send_header('Content-Type','text/html; charset=utf-8');self.send_header('Content-Length',str(len(data)));self.send_header('Cache-Control','no-store');self.end_headers();self.wfile.write(data);return
        image_match=re.fullmatch(r'/avatars/(\d+_[a-f0-9]+)\.(png|jpeg|gif|webp)',path)
        if image_match:
            image_path=AVATAR_DIR/(image_match.group(1)+'.'+image_match.group(2))
            try:data=image_path.read_bytes()
            except OSError:self.send_error(404);return
            self.send_response(200);self.send_header('Content-Type','image/'+image_match.group(2));self.send_header('Content-Length',str(len(data)));self.send_header('Cache-Control','public, max-age=86400');self.end_headers();self.wfile.write(data);return
        if path=='/health' or path.startswith('/api/'):
            self.api_get(path);return
        self.send_error(404)
    def api_get(self,path):
        if path=='/health': self.send_json(200,{'ok':True});return
        uid=self.require_user()
        if not uid:return
        with connect() as c:
            if path=='/api/me':
                user=c.execute('SELECT id,username,profile FROM users WHERE id=?',(uid,)).fetchone()
                servers=c.execute('SELECT s.id,s.name,s.about FROM servers s JOIN server_members m ON m.server_id=s.id WHERE m.user_id=? ORDER BY s.name',(uid,)).fetchall()
                friends=c.execute('SELECT u.username,u.profile,EXISTS(SELECT 1 FROM sessions se WHERE se.user_id=u.id AND se.last_seen>?) AS online FROM friends f JOIN users u ON u.id=CASE WHEN f.user_a=? THEN f.user_b ELSE f.user_a END WHERE f.user_a=? OR f.user_b=? ORDER BY u.username',(int(time.time())-60,uid,uid,uid)).fetchall()
                incoming=c.execute('SELECT u.username FROM friend_requests r JOIN users u ON u.id=r.from_id WHERE r.to_id=?',(uid,)).fetchall()
                outgoing=c.execute('SELECT u.username FROM friend_requests r JOIN users u ON u.id=r.to_id WHERE r.from_id=?',(uid,)).fetchall()
                self.send_json(200,{'user':{'username':user['username'],'profile':json.loads(user['profile'])},'servers':[dict(x) for x in servers],'friends':[{'username':x['username'],'profile':json.loads(x['profile']),'online':bool(x['online']) and json.loads(x['profile']).get('status')!='Invisible'} for x in friends],'incoming':[x['username'] for x in incoming],'outgoing':[x['username'] for x in outgoing]});return
            if path=='/api/ping': c.execute('UPDATE sessions SET last_seen=? WHERE user_id=?',(int(time.time()),uid)); self.send_json(200,{'ok':True});return
            match=re.fullmatch(r'/api/invites/([A-Za-z0-9_-]+)',path)
            if match:
                row=c.execute('SELECT s.name,s.about FROM invites i JOIN servers s ON s.id=i.server_id WHERE i.code=?',(match.group(1),)).fetchone()
                if not row:self.send_json(404,{'error':'Invite not found or expired'});return
                self.send_json(200,dict(row));return
            match=re.fullmatch(r'/api/servers/([^/]+)/channels',path)
            if match:
                sid=unquote(match.group(1))
                if not c.execute('SELECT 1 FROM server_members WHERE server_id=? AND user_id=?',(sid,uid)).fetchone():self.send_json(403,{'error':'You are not in this server'});return
                rows=c.execute('SELECT name FROM channels WHERE server_id=? ORDER BY id',(sid,)).fetchall();self.send_json(200,{'channels':[x['name'] for x in rows]});return
            match=re.fullmatch(r'/api/servers/([^/]+)/online',path)
            if match:
                sid=unquote(match.group(1))
                if not c.execute('SELECT 1 FROM server_members WHERE server_id=? AND user_id=?',(sid,uid)).fetchone():self.send_json(403,{'error':'You are not in this server'});return
                rows=c.execute('SELECT DISTINCT u.username,u.profile FROM server_members m JOIN users u ON u.id=m.user_id JOIN sessions se ON se.user_id=u.id WHERE m.server_id=? AND se.last_seen>?',(sid,int(time.time())-60)).fetchall()
                users=[{'username':x['username'],'profile':json.loads(x['profile'])} for x in rows if json.loads(x['profile']).get('status')!='Invisible'];self.send_json(200,{'users':users});return
            match=re.fullmatch(r'/api/servers/([^/]+)/channels/([^/]+)/messages',path)
            if match:
                sid,ch=map(unquote,match.groups())
                if not c.execute('SELECT 1 FROM server_members WHERE server_id=? AND user_id=?',(sid,uid)).fetchone():self.send_json(403,{'error':'You are not in this server'});return
                rows=c.execute('SELECT u.username,u.profile,m.body,m.created_at FROM messages m JOIN channels ch ON ch.id=m.channel_id JOIN users u ON u.id=m.user_id WHERE ch.server_id=? AND ch.name=? ORDER BY m.id DESC LIMIT 100',(sid,ch)).fetchall()
                self.send_json(200,{'messages':[{'username':x['username'],'profile':json.loads(x['profile']),'body':x['body'],'createdAt':x['created_at']} for x in reversed(rows)]});return
            match=re.fullmatch(r'/api/dms/([^/]+)/messages',path)
            if match:
                name=unquote(match.group(1));other=c.execute('SELECT id FROM users WHERE username=? COLLATE NOCASE',(name,)).fetchone()
                if not other:self.send_json(404,{'error':'User not found'});return
                if not c.execute('SELECT 1 FROM friends WHERE (user_a=? AND user_b=?) OR (user_a=? AND user_b=?)',(uid,other['id'],other['id'],uid)).fetchone():self.send_json(403,{'error':'Add this person as a friend first'});return
                rows=c.execute('SELECT u.username,u.profile,m.body,m.created_at FROM dm_messages m JOIN users u ON u.id=m.from_id WHERE (m.from_id=? AND m.to_id=?) OR (m.from_id=? AND m.to_id=?) ORDER BY m.id DESC LIMIT 100',(uid,other['id'],other['id'],uid)).fetchall()
                self.send_json(200,{'messages':[{'username':x['username'],'profile':json.loads(x['profile']),'body':x['body'],'createdAt':x['created_at']} for x in reversed(rows)]});return
        self.send_json(404,{'error':'Not found'})
    def do_POST(self): self.api_write('POST')
    def do_PATCH(self): self.api_write('PATCH')
    def api_write(self,method):
        path=urlparse(self.path).path
        try:data=self.body()
        except Exception as e:self.send_json(400,{'error':str(e)});return
        try:
            if FROZEN and path=='/desktop/config' and method=='POST':
                raw=str(data.get('url','')).strip();parsed=urlparse(raw)
                if parsed.scheme not in ('http','https') or not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment:
                    self.send_json(400,{'error':'Enter the website base address, such as https://chat.example.com'});return
                try:local_port=parsed.port or 80
                except ValueError:self.send_json(400,{'error':'Enter a valid website address and port'});return
                if parsed.scheme=='http' and parsed.hostname=='::1':
                    self.send_json(400,{'error':'Use http://localhost:8080 for a local Gather server'});return
                target=raw.rstrip('/')
                local_setup=parsed.scheme=='http' and parsed.hostname in ('localhost','127.0.0.1') and parsed.path in ('','/')
                if local_setup and not ensure_local_server(local_port):
                    self.send_json(503,{'error':f'Gather could not start on port {local_port}. Check that the port is available, then try again.'});return
                write_desktop_config({'url':target})
                self.send_json(200,{'url':target,'localServerStarted':local_setup});return
            if path=='/api/register':
                username=str(data.get('username','')).strip();password=str(data.get('password',''))
                if not re.fullmatch(r'[A-Za-z0-9_.-]{3,24}',username):self.send_json(400,{'error':'Username must be 3–24 letters, numbers, dots, dashes, or underscores'});return
                if len(password)<8:self.send_json(400,{'error':'Password must be at least 8 characters'});return
                salt=secrets.token_bytes(16);hashed=hashlib.pbkdf2_hmac('sha256',password.encode(),salt,310000)
                with connect() as c:
                    cur=c.execute('INSERT INTO users(username,password_hash,salt,profile) VALUES(?,?,?,?)',(username,hashed.hex(),salt,json.dumps({'name':username,'status':'Online','about':'','avatar':''})));uid=cur.lastrowid
                    token=secrets.token_urlsafe(32);c.execute('INSERT INTO sessions(token,user_id,last_seen) VALUES(?,?,?)',(token,uid,int(time.time())))
                self.send_json(201,{'ok':True},self.cookie(token));return
            if path=='/api/login':
                username=str(data.get('username','')).strip();password=str(data.get('password',''))
                with connect() as c: row=c.execute('SELECT id,password_hash,salt FROM users WHERE username=? COLLATE NOCASE',(username,)).fetchone()
                if not row or not hmac.compare_digest(hashlib.pbkdf2_hmac('sha256',password.encode(),row['salt'],310000).hex(),row['password_hash']):self.send_json(401,{'error':'Username or password is incorrect'});return
                token=secrets.token_urlsafe(32)
                with connect() as c:c.execute('INSERT INTO sessions(token,user_id,last_seen) VALUES(?,?,?)',(token,row['id'],int(time.time())))
                self.send_json(200,{'ok':True},self.cookie(token));return
            if path=='/api/logout':
                raw=self.headers.get('Cookie','');token=next((p.split('=',1)[1] for p in raw.split('; ') if p.startswith('gather_session=')),None)
                if token:
                    with connect() as c:c.execute('DELETE FROM sessions WHERE token=?',(token,))
                self.send_json(200,{'ok':True},self.cookie('',True));return
            uid=self.require_user()
            if not uid:return
            with connect() as c:
                if path=='/api/profile' and method=='PATCH':
                    user=c.execute('SELECT profile FROM users WHERE id=?',(uid,)).fetchone();old=json.loads(user['profile'])
                    try:
                        update=dict(data)
                        if str(update.get('avatar','')).startswith('data:'):
                            image,kind=decode_avatar(update['avatar']);AVATAR_DIR.mkdir(exist_ok=True);filename=f'{uid}_{secrets.token_hex(8)}.{kind}';(AVATAR_DIR/filename).write_bytes(image);update['avatar']='/avatars/'+filename
                        old.update(clean_profile(update))
                    except ValueError as e:self.send_json(400,{'error':str(e)});return
                    c.execute('UPDATE users SET profile=? WHERE id=?',(json.dumps(old),uid));self.send_json(200,{'profile':old});return
                if path=='/api/servers':
                    name=str(data.get('name','')).strip()[:32];about=str(data.get('about','')).strip()[:120]
                    if not name:self.send_json(400,{'error':'Server name is required'});return
                    sid=secrets.token_urlsafe(9)
                    c.execute('INSERT INTO servers(id,name,about,owner_id) VALUES(?,?,?,?)',(sid,name,about,uid));c.execute('INSERT INTO server_members(server_id,user_id,joined_at) VALUES(?,?,?)',(sid,uid,int(time.time())));c.execute('INSERT INTO channels(server_id,name) VALUES(?,?)',(sid,'general'))
                    self.send_json(201,{'id':sid,'name':name,'about':about});return
                if path=='/api/invites':
                    sid=str(data.get('serverId',''))
                    if not c.execute('SELECT 1 FROM server_members WHERE server_id=? AND user_id=?',(sid,uid)).fetchone():self.send_json(403,{'error':'You are not in this server'});return
                    code=secrets.token_urlsafe(8);c.execute('INSERT INTO invites(code,server_id,created_by,created_at) VALUES(?,?,?,?)',(code,sid,uid,int(time.time())));self.send_json(201,{'code':code});return
                if path=='/api/invites/join':
                    code=str(data.get('code',''));row=c.execute('SELECT server_id FROM invites WHERE code=?',(code,)).fetchone()
                    if not row:self.send_json(404,{'error':'Invite not found or expired'});return
                    c.execute('INSERT OR IGNORE INTO server_members(server_id,user_id,joined_at) VALUES(?,?,?)',(row['server_id'],uid,int(time.time())));s=c.execute('SELECT id,name,about FROM servers WHERE id=?',(row['server_id'],)).fetchone();self.send_json(200,dict(s));return
                match=re.fullmatch(r'/api/servers/([^/]+)/channels',path)
                if match:
                    sid=unquote(match.group(1));name=str(data.get('name','')).lower().strip()
                    name=re.sub(r'[^a-z0-9-]+','-',name).strip('-')[:40]
                    if not name:self.send_json(400,{'error':'Channel name is required'});return
                    if not c.execute('SELECT 1 FROM server_members WHERE server_id=? AND user_id=?',(sid,uid)).fetchone():self.send_json(403,{'error':'You are not in this server'});return
                    c.execute('INSERT INTO channels(server_id,name) VALUES(?,?)',(sid,name));self.send_json(201,{'name':name});return
                if path=='/api/friends/request':
                    name=str(data.get('username','')).strip()
                    if name.startswith('@'):name=name[1:].strip()
                    if not name:self.send_json(400,{'error':'Enter their username'});return
                    other=c.execute('SELECT id FROM users WHERE username=? COLLATE NOCASE',(name,)).fetchone()
                    if not other:self.send_json(404,{'error':f'No account named "{name}" was found on this Gather website. Check the username and make sure they registered on this same website.'});return
                    oid=other['id']
                    if oid==uid:self.send_json(400,{'error':'You cannot add yourself'});return
                    if c.execute('SELECT 1 FROM friends WHERE (user_a=? AND user_b=?) OR (user_a=? AND user_b=?)',(uid,oid,oid,uid)).fetchone():self.send_json(409,{'error':'You are already friends'});return
                    if c.execute('SELECT 1 FROM friend_requests WHERE from_id=? AND to_id=?',(oid,uid)).fetchone():self.send_json(409,{'error':'They already sent you a request; accept it in your friend requests'});return
                    c.execute('INSERT OR IGNORE INTO friend_requests(from_id,to_id,created_at) VALUES(?,?,?)',(uid,oid,int(time.time())));self.send_json(201,{'ok':True});return
                if path=='/api/friends/respond':
                    name=str(data.get('username','')).strip();accept=bool(data.get('accept'));row=c.execute('SELECT id FROM users WHERE username=? COLLATE NOCASE',(name,)).fetchone()
                    if not row:self.send_json(404,{'error':'User not found'});return
                    other=row['id'];deleted=c.execute('DELETE FROM friend_requests WHERE from_id=? AND to_id=?',(other,uid)).rowcount
                    if not deleted:self.send_json(404,{'error':'Friend request not found'});return
                    if accept:c.execute('INSERT OR IGNORE INTO friends(user_a,user_b,created_at) VALUES(?,?,?)',(min(uid,other),max(uid,other),int(time.time())))
                    self.send_json(200,{'ok':True});return
                match=re.fullmatch(r'/api/servers/([^/]+)/channels/([^/]+)/messages',path)
                if match:
                    sid,ch=map(unquote,match.groups());body=str(data.get('body','')).strip()
                    if not body or len(body)>4000:self.send_json(400,{'error':'Message must be 1–4000 characters'});return
                    if not c.execute('SELECT 1 FROM server_members WHERE server_id=? AND user_id=?',(sid,uid)).fetchone():self.send_json(403,{'error':'You are not in this server'});return
                    channel=c.execute('SELECT id FROM channels WHERE server_id=? AND name=?',(sid,ch)).fetchone()
                    if not channel:self.send_json(404,{'error':'Channel not found'});return
                    c.execute('INSERT INTO messages(channel_id,user_id,body,created_at) VALUES(?,?,?,?)',(channel['id'],uid,body,int(time.time())));self.send_json(201,{'ok':True});return
                match=re.fullmatch(r'/api/dms/([^/]+)/messages',path)
                if match:
                    name=unquote(match.group(1));other=c.execute('SELECT id FROM users WHERE username=? COLLATE NOCASE',(name,)).fetchone();body=str(data.get('body','')).strip()
                    if not other:self.send_json(404,{'error':'User not found'});return
                    if not body or len(body)>4000:self.send_json(400,{'error':'Message must be 1–4000 characters'});return
                    oid=other['id']
                    if not c.execute('SELECT 1 FROM friends WHERE (user_a=? AND user_b=?) OR (user_a=? AND user_b=?)',(uid,oid,oid,uid)).fetchone():self.send_json(403,{'error':'Add this person as a friend first'});return
                    c.execute('INSERT INTO dm_messages(from_id,to_id,body,created_at) VALUES(?,?,?,?)',(uid,oid,body,int(time.time())));self.send_json(201,{'ok':True});return
        except sqlite3.IntegrityError:
            self.send_json(409,{'error':'That username is already taken'});return
        except Exception as e:
            self.send_json(500,{'error':'Server error: '+str(e)});return
        self.send_json(404,{'error':'Not found'})
    def do_OPTIONS(self): self.send_response(204);self.end_headers()

if __name__=='__main__':
    if FROZEN and len(sys.argv)>2 and sys.argv[1]=='--background-server':
        try:local_port=int(sys.argv[2])
        except ValueError:raise SystemExit(2)
        init_db()
        try:http=GatherHTTPServer(('127.0.0.1',local_port),Handler)
        except OSError:raise SystemExit(1)
        Thread(target=http.serve_forever,daemon=True).start()
        while time.monotonic()-http.last_activity<60:time.sleep(1)
        http.shutdown();http.server_close()
        raise SystemExit
    if not FROZEN:
        init_db()
        print(f'Gather is running at http://localhost:{PORT}')
        print('For other people to connect, host this app on a public HTTPS server and share its URL.')
        ThreadingHTTPServer(('0.0.0.0',PORT),Handler).serve_forever()
        raise SystemExit

    def open_browser(url):
        candidates=[(Path(os.environ.get('ProgramFiles','C:/Program Files'))/'Mozilla Firefox/firefox.exe','firefox'),(Path(os.environ.get('ProgramFiles(x86)','C:/Program Files (x86)'))/'Mozilla Firefox/firefox.exe','firefox'),(Path(os.environ.get('LOCALAPPDATA',''))/'Programs/Firefox/firefox.exe','firefox'),(Path(os.environ.get('ProgramFiles','C:/Program Files'))/'Chromium/Application/chrome.exe','chromium'),(Path(os.environ.get('ProgramFiles','C:/Program Files'))/'Google/Chrome/Application/chrome.exe','chromium'),(Path(os.environ.get('LOCALAPPDATA',''))/'Google/Chrome/Application/chrome.exe','chromium')]
        browser=next(((p,kind) for p,kind in candidates if p.is_file()),None)
        if not browser:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0,'Install Chromium or Firefox to run Gather.','Gather browser not found',0x10);return None,None
        executable,kind=browser;browser_profile=APP_DATA_DIR/(f'{kind}-profile');browser_profile.mkdir(exist_ok=True)
        args=[str(executable),f'--app={url}','--new-window','--no-first-run',f'--user-data-dir={browser_profile}'] if kind=='chromium' else [str(executable),'-no-remote','-profile',str(browser_profile),'--kiosk',url]
        try:return subprocess.Popen(args),kind
        except OSError as error:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0,str(error),'Could not start Gather browser',0x10);return None,None

    settings=read_desktop_config()
    configured_url=settings.get('url','')
    parsed=urlparse(configured_url)
    is_loopback=bool(configured_url and parsed.scheme=='http' and parsed.hostname in ('localhost','127.0.0.1') and parsed.path in ('','/') and not parsed.query and not parsed.fragment)
    local_port=(parsed.port or 80) if is_loopback else None
    if configured_url and is_loopback:
        already_running=local_server_is_running(local_port)
        if not already_running:
            init_db()
            try: http=GatherHTTPServer(('127.0.0.1',local_port),Handler)
            except OSError:
                import ctypes
                ctypes.windll.user32.MessageBoxW(0,f'Could not start Gather on port {local_port}. Close the other program using that port, then reopen Gather.','Gather server unavailable',0x10)
                raise SystemExit(1)
            Thread(target=http.serve_forever,daemon=True).start()
            process,kind=open_browser(configured_url)
            if process:
                while time.monotonic()-http.last_activity<60:time.sleep(1)
            http.shutdown();http.server_close()
            raise SystemExit
        process,kind=open_browser(configured_url)
        if process and kind=='firefox':process.wait()
        raise SystemExit
    if settings.get('url'):
        process,kind=open_browser(settings['url'])
        if process and kind=='firefox':process.wait()
        raise SystemExit

    http=GatherHTTPServer(('127.0.0.1',0),Handler)
    address=f'http://127.0.0.1:{http.server_address[1]}'
    Thread(target=http.serve_forever,daemon=True).start()
    process,kind=open_browser(address)
    if process:
        while time.monotonic()-http.last_activity<60:time.sleep(1)
    http.shutdown();http.server_close()
