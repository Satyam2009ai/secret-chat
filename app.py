import os
import json
import time
import uuid
import sqlite3
from datetime import datetime
from flask import Flask, render_template, request, Response
from flask_socketio import SocketIO, emit, join_room, leave_room

app = Flask(__name__)
app.config['SECRET_KEY'] = 'ghost-vault-super-secret-key'

socketio = SocketIO(
    app,
    cors_allowed_origins="*",
    async_mode="threading",
    max_http_buffer_size=35 * 1024 * 1024,
    ping_timeout=60,
    ping_interval=25
)

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'vault_chat.db')

# Live online presence & pending knock (messages are stored permanently in SQLite)
active_users = {}      # room_id -> { sid: name }
pending_knocks = {}    # room_id -> { sender, sender_key, ts }
sid_to_room = {}       # sid -> room_id


def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS rooms (
                room_id TEXT PRIMARY KEY,
                pin TEXT NOT NULL,
                created_at REAL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY,
                room_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                text TEXT,
                sticker_id TEXT,
                file_data TEXT,
                file_name TEXT,
                file_type TEXT,
                file_size INTEGER,
                sender TEXT NOT NULL,
                sender_key TEXT NOT NULL,
                sender_sid TEXT,
                edited INTEGER DEFAULT 0,
                reply_to TEXT,
                seen INTEGER DEFAULT 0,
                time_str TEXT,
                ts REAL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_msg_room_ts ON messages(room_id, ts)")
        conn.commit()


init_db()


def now_hhmm():
    return datetime.now().strftime("%I:%M %p").lstrip("0")


def broadcast_room_status(room_id):
    users = active_users.get(room_id, {})
    user_list = [{'sid': s, 'name': n} for s, n in users.items()]
    emit('room_status', {
        'count': len(users),
        'users': user_list
    }, to=room_id)


def sanitize_reply(reply_data):
    if not isinstance(reply_data, dict):
        return None
    r_id = str(reply_data.get('id', '')).strip()
    r_sender = str(reply_data.get('sender', '')).strip()[:24]
    r_text = str(reply_data.get('text', '')).strip()[:120]
    if not r_id or not r_text:
        return None
    return {'id': r_id, 'sender': r_sender, 'text': r_text}


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/sw.js')
def service_worker():
    js = """
self.addEventListener('install', (e) => self.skipWaiting());
self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));
self.addEventListener('notificationclick', (e) => {
  e.notification.close();
  e.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((clients) => {
      if (clients.length > 0) return clients[0].focus();
      return self.clients.openWindow('/');
    })
  );
});
"""
    return Response(js, mimetype='application/javascript')


@socketio.on('join_vault')
def handle_join(data):
    room_id = str(data.get('room', '')).strip().lower()
    pin = str(data.get('pin', '')).strip()
    name = str(data.get('name', '')).strip()
    is_reconnect = bool(data.get('isReconnect', False))
    sid = request.sid

    if not name:
        emit('join_error', {'msg': 'Apna Nickname daalo (dono partner alag naam rakho, jaise R aur P)!'})
        return

    if not room_id or len(pin) < 4:
        emit('join_error', {'msg': 'Room name aur kam se kam 4-digit PIN daalo!'})
        return

    with get_db() as conn:
        row = conn.execute("SELECT pin FROM rooms WHERE room_id = ?", (room_id,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO rooms (room_id, pin, created_at) VALUES (?, ?, ?)",
                (room_id, pin, time.time())
            )
            conn.commit()
        elif row['pin'] != pin:
            emit('join_error', {'msg': 'Galat PIN hai! Sahi secret PIN enter karo.'})
            return

    if room_id not in active_users:
        active_users[room_id] = {}

    users = active_users[room_id]
    my_key = name.lower()

    # Agar same nickname ka purana stale socket reconnect hua hai to usko replace karo
    stale_sids = [s for s, n in users.items() if s != sid and n.lower() == my_key]
    if stale_sids:
        if is_reconnect:
            for old_s in stale_sids:
                users.pop(old_s, None)
                sid_to_room.pop(old_s, None)
        else:
            emit('join_error', {'msg': 'Ye nickname tumhare partner ne liya hai! Apna alag nickname daalo.'})
            return

    if len(users) >= 2 and sid not in users:
        emit('join_error', {'msg': 'Room Locked hai! Is room mein already 2 log baat kar rahe hain.'})
        return

    join_room(room_id)
    users[sid] = name
    sid_to_room[sid] = room_id

    emit('join_success', {
        'room': room_id,
        'mySid': sid,
        'myName': name,
        'isReconnect': is_reconnect
    })

    broadcast_room_status(room_id)

    pk = pending_knocks.get(room_id)
    if pk and pk['sender_key'] != my_key:
        emit('knock_received', {
            'sender': pk['sender'],
            'msg': 'Study Reminder: Physics notes update check kar lo!'
        })
        pending_knocks.pop(room_id, None)

    # SQLite se poori permanent chat history bhejo (kabhi auto-delete nahi hoti)
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM messages WHERE room_id = ? ORDER BY ts ASC",
            (room_id,)
        ).fetchall()

    for item in rows:
        reply_obj = json.loads(item['reply_to']) if item['reply_to'] else None
        if item['kind'] == 'text':
            emit('receive_message', {
                'id': item['id'],
                'text': item['text'],
                'sender': item['sender'],
                'senderSid': item['sender_sid'],
                'fromHistory': True,
                'edited': bool(item['edited']),
                'replyTo': reply_obj,
                'seen': bool(item['seen']),
                'timeStr': item['time_str'] or '',
                'ts': item['ts']
            })
        elif item['kind'] == 'sticker':
            emit('receive_sticker', {
                'id': item['id'],
                'stickerId': item['sticker_id'],
                'sender': item['sender'],
                'senderSid': item['sender_sid'],
                'fromHistory': True,
                'replyTo': reply_obj,
                'seen': bool(item['seen']),
                'timeStr': item['time_str'] or '',
                'ts': item['ts']
            })
        elif item['kind'] == 'file':
            emit('receive_file', {
                'id': item['id'],
                'fileData': item['file_data'],
                'fileName': item['file_name'],
                'fileType': item['file_type'],
                'fileSize': item['file_size'],
                'sender': item['sender'],
                'senderSid': item['sender_sid'],
                'fromHistory': True,
                'replyTo': reply_obj,
                'seen': bool(item['seen']),
                'timeStr': item['time_str'] or '',
                'ts': item['ts']
            })


@socketio.on('send_message')
def handle_message(data):
    sid = request.sid
    room_id = sid_to_room.get(sid)
    if not room_id or room_id not in active_users:
        return

    text = str(data.get('text', '')).strip()
    reply_to = sanitize_reply(data.get('replyTo'))
    if not text:
        return

    sender_name = active_users[room_id].get(sid, 'Partner')
    sender_key = sender_name.lower()
    msg_id = uuid.uuid4().hex[:12]
    t_str = now_hhmm()
    now_ts = time.time()

    with get_db() as conn:
        conn.execute("""
            INSERT INTO messages
            (id, room_id, kind, text, sender, sender_key, sender_sid, edited, reply_to, seen, time_str, ts)
            VALUES (?, ?, 'text', ?, ?, ?, ?, 0, ?, 0, ?, ?)
        """, (
            msg_id, room_id, text, sender_name, sender_key, sid,
            json.dumps(reply_to) if reply_to else None, t_str, now_ts
        ))
        conn.commit()

    emit('receive_message', {
        'id': msg_id,
        'text': text,
        'sender': sender_name,
        'senderSid': sid,
        'fromHistory': False,
        'edited': False,
        'replyTo': reply_to,
        'seen': False,
        'timeStr': t_str,
        'ts': now_ts
    }, to=room_id)


@socketio.on('send_sticker')
def handle_sticker(data):
    sid = request.sid
    room_id = sid_to_room.get(sid)
    if not room_id or room_id not in active_users:
        return

    sticker_id = str(data.get('stickerId', '')).strip()
    reply_to = sanitize_reply(data.get('replyTo'))
    if not sticker_id:
        return

    sender_name = active_users[room_id].get(sid, 'Partner')
    sender_key = sender_name.lower()
    msg_id = uuid.uuid4().hex[:12]
    t_str = now_hhmm()
    now_ts = time.time()

    with get_db() as conn:
        conn.execute("""
            INSERT INTO messages
            (id, room_id, kind, sticker_id, sender, sender_key, sender_sid, edited, reply_to, seen, time_str, ts)
            VALUES (?, ?, 'sticker', ?, ?, ?, ?, 0, ?, 0, ?, ?)
        """, (
            msg_id, room_id, sticker_id, sender_name, sender_key, sid,
            json.dumps(reply_to) if reply_to else None, t_str, now_ts
        ))
        conn.commit()

    emit('receive_sticker', {
        'id': msg_id,
        'stickerId': sticker_id,
        'sender': sender_name,
        'senderSid': sid,
        'fromHistory': False,
        'replyTo': reply_to,
        'seen': False,
        'timeStr': t_str,
        'ts': now_ts
    }, to=room_id)


@socketio.on('send_file')
def handle_send_file(data):
    sid = request.sid
    room_id = sid_to_room.get(sid)
    if not room_id or room_id not in active_users:
        return

    file_data = data.get('fileData')
    file_name = str(data.get('fileName', 'file')).strip() or 'file'
    file_type = str(data.get('fileType', 'application/octet-stream')).strip()
    file_size = int(data.get('fileSize', 0))
    reply_to = sanitize_reply(data.get('replyTo'))

    if not file_data:
        return

    sender_name = active_users[room_id].get(sid, 'Partner')
    sender_key = sender_name.lower()
    file_id = uuid.uuid4().hex[:12]
    t_str = now_hhmm()
    now_ts = time.time()

    with get_db() as conn:
        conn.execute("""
            INSERT INTO messages
            (id, room_id, kind, file_data, file_name, file_type, file_size, sender, sender_key, sender_sid, edited, reply_to, seen, time_str, ts)
            VALUES (?, ?, 'file', ?, ?, ?, ?, ?, ?, ?, 0, ?, 0, ?, ?)
        """, (
            file_id, room_id, file_data, file_name, file_type, file_size,
            sender_name, sender_key, sid,
            json.dumps(reply_to) if reply_to else None, t_str, now_ts
        ))
        conn.commit()

    emit('receive_file', {
        'id': file_id,
        'fileData': file_data,
        'fileName': file_name,
        'fileType': file_type,
        'fileSize': file_size,
        'sender': sender_name,
        'senderSid': sid,
        'fromHistory': False,
        'replyTo': reply_to,
        'seen': False,
        'timeStr': t_str,
        'ts': now_ts
    }, to=room_id)


@socketio.on('mark_seen')
def handle_mark_seen(data):
    sid = request.sid
    room_id = sid_to_room.get(sid)
    if not room_id or room_id not in active_users:
        return

    msg_ids = [str(x) for x in data.get('msgIds', []) if x]
    if not msg_ids:
        return

    viewer_name = active_users[room_id].get(sid, '')
    viewer_key = viewer_name.lower()

    actually_seen = []
    with get_db() as conn:
        for mid in msg_ids:
            cur = conn.execute(
                "UPDATE messages SET seen = 1 WHERE room_id = ? AND id = ? AND sender_key != ? AND seen = 0",
                (room_id, mid, viewer_key)
            )
            if cur.rowcount > 0:
                actually_seen.append(mid)
        conn.commit()

    if actually_seen:
        emit('messages_seen', {
            'msgIds': actually_seen,
            'seenBy': viewer_name
        }, to=room_id)


@socketio.on('edit_message')
def handle_edit_message(data):
    sid = request.sid
    room_id = sid_to_room.get(sid)
    if not room_id or room_id not in active_users:
        return

    msg_id = str(data.get('msgId', '')).strip()
    new_text = str(data.get('newText', '')).strip()
    if not msg_id or not new_text:
        return

    editor_key = active_users[room_id].get(sid, '').lower()

    with get_db() as conn:
        conn.execute(
            "UPDATE messages SET text = ?, edited = 1 WHERE room_id = ? AND id = ? AND kind = 'text' AND sender_key = ?",
            (new_text, room_id, msg_id, editor_key)
        )
        conn.commit()

    emit('message_edited', {
        'msgId': msg_id,
        'newText': new_text,
        'editorSid': sid
    }, to=room_id)


@socketio.on('delete_message')
def handle_delete_message(data):
    sid = request.sid
    room_id = sid_to_room.get(sid)
    if not room_id or room_id not in active_users:
        return

    msg_id = str(data.get('msgId', '')).strip()
    if not msg_id:
        return

    # Sirf manual delete par database aur dono phones se delete hoga
    with get_db() as conn:
        conn.execute("DELETE FROM messages WHERE room_id = ? AND id = ?", (room_id, msg_id))
        conn.commit()

    emit('message_deleted', {
        'msgId': msg_id,
        'deletedBy': active_users[room_id].get(sid, 'Partner')
    }, to=room_id)


@socketio.on('clear_all_chat')
def handle_clear_all():
    sid = request.sid
    room_id = sid_to_room.get(sid)
    if not room_id or room_id not in active_users:
        return

    with get_db() as conn:
        conn.execute("DELETE FROM messages WHERE room_id = ?", (room_id,))
        conn.commit()

    emit('chat_cleared', {}, to=room_id)


@socketio.on('typing')
def handle_typing(data):
    sid = request.sid
    room_id = sid_to_room.get(sid)
    if room_id and room_id in active_users:
        emit('partner_typing', {'isTyping': bool(data.get('isTyping'))}, to=room_id, include_self=False)


@socketio.on('knock_partner')
def handle_knock():
    sid = request.sid
    room_id = sid_to_room.get(sid)
    if not room_id or room_id not in active_users:
        return

    users = active_users[room_id]
    sender_name = users.get(sid, 'Partner')

    if len(users) >= 2:
        emit('knock_received', {
            'sender': sender_name,
            'msg': 'Study Reminder: Physics notes update check kar lo!'
        }, to=room_id, include_self=False)
        emit('knock_status', {
            'delivered': True,
            'msg': 'Partner ke phone par disguised notification pahunch gaya!'
        })
    else:
        pending_knocks[room_id] = {
            'sender': sender_name,
            'sender_key': sender_name.lower(),
            'ts': time.time()
        }
        emit('knock_status', {
            'delivered': False,
            'msg': 'Partner abhi offline hai! Jaise hi wo room kholenge, alert mil jayega.'
        })


# --- WebRTC Voice & Video Call Signaling ---

@socketio.on('call_request')
def handle_call_request(data):
    sid = request.sid
    room_id = sid_to_room.get(sid)
    if room_id and room_id in active_users:
        caller_name = active_users[room_id].get(sid, 'Partner')
        emit('incoming_call', {
            'callType': data.get('callType', 'video'),
            'callerName': caller_name
        }, to=room_id, include_self=False)


@socketio.on('call_accept')
def handle_call_accept(data):
    sid = request.sid
    room_id = sid_to_room.get(sid)
    if room_id:
        emit('call_accepted', {'callType': data.get('callType', 'video')}, to=room_id, include_self=False)


@socketio.on('call_reject')
def handle_call_reject():
    sid = request.sid
    room_id = sid_to_room.get(sid)
    if room_id:
        emit('call_rejected', {}, to=room_id, include_self=False)


@socketio.on('call_end')
def handle_call_end():
    sid = request.sid
    room_id = sid_to_room.get(sid)
    if room_id:
        emit('call_ended', {}, to=room_id, include_self=False)


@socketio.on('webrtc_offer')
def handle_offer(data):
    sid = request.sid
    room_id = sid_to_room.get(sid)
    if room_id:
        emit('webrtc_offer', data, to=room_id, include_self=False)


@socketio.on('webrtc_answer')
def handle_answer(data):
    sid = request.sid
    room_id = sid_to_room.get(sid)
    if room_id:
        emit('webrtc_answer', data, to=room_id, include_self=False)


@socketio.on('webrtc_ice')
def handle_ice(data):
    sid = request.sid
    room_id = sid_to_room.get(sid)
    if room_id:
        emit('webrtc_ice', data, to=room_id, include_self=False)


@socketio.on('leave_vault')
@socketio.on('disconnect')
def handle_disconnect():
    sid = request.sid
    room_id = sid_to_room.pop(sid, None)
    if room_id and room_id in active_users:
        leave_room(room_id)
        active_users[room_id].pop(sid, None)
        emit('call_ended', {}, to=room_id)
        emit('partner_typing', {'isTyping': False}, to=room_id)
        broadcast_room_status(room_id)
        if len(active_users[room_id]) == 0:
            active_users.pop(room_id, None)


if __name__ == '__main__':
    socketio.run(app, host='0.0.0.0', debug=True, port=5001)
